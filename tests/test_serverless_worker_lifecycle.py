"""Check Spark ownership at the worker's readiness boundary."""

from __future__ import annotations

import io
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from jupyter_databricks_kernel import _serverless_worker as worker


@pytest.mark.parametrize("stop_fails", [False, True], ids=["stop-ok", "stop-fails"])
@pytest.mark.parametrize(
    "failure_method", ["write", "flush", None], ids=["write", "flush", "eof"]
)
def test_serve_stops_owned_spark_and_removes_project(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_method: str | None,
    stop_fails: bool,
) -> None:
    owned = Mock(spec=["stop"])
    writer = Mock(spec=io.BytesIO)
    failure = BrokenPipeError("cannot publish ready")
    stop_failure = RuntimeError("cannot stop owned Spark") if stop_fails else None
    owned.stop.side_effect = stop_failure
    expected = failure if failure_method is not None else stop_failure
    if failure_method is not None:
        getattr(writer, failure_method).side_effect = failure
    projects: list[Path] = []

    def fake_spark(host: str, principal_id: str) -> Mock:
        assert (host, principal_id) == ("https://example.test", "fixture-principal")
        projects.append(Path.cwd())
        return owned

    with monkeypatch.context() as state:
        state.chdir(tmp_path)
        state.setattr(sys, "path", sys.path.copy())
        state.setattr(worker, "_spark", fake_spark)
        args = (
            iter(()),
            writer,
            -1,
            "fixture:",
            "https://example.test",
            "fixture-principal",
        )
        if expected is None:
            worker._serve(*args)
        else:
            with pytest.raises(type(expected)) as caught:
                worker._serve(*args)
            assert caught.value is expected

    writer.write.assert_called_once_with(
        worker._encode_frame("fixture:", {"kind": "ready", "id": 0})
    )
    assert writer.flush.call_count == (0 if failure_method == "write" else 1)
    assert len(projects) == 1
    assert projects[0].name == "project" and not projects[0].parent.exists()
    owned.stop.assert_called_once_with()


def test_serve_reports_spark_acquisition_failure_without_reading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = Mock()

    def requests():
        read()
        yield b'{"kind":"execute","id":1}\n'

    writer = Mock(spec=io.BytesIO)
    projects: list[Path] = []

    def fail_spark(host: str, principal_id: str) -> None:
        assert (host, principal_id) == ("https://example.test", "fixture-principal")
        projects.append(Path.cwd())
        raise RuntimeError("fake Spark acquisition failed")

    with monkeypatch.context() as state:
        state.chdir(tmp_path)
        state.setattr(sys, "path", sys.path.copy())
        state.setattr(worker, "_spark", fail_spark)
        worker._serve(
            requests(),
            writer,
            -1,
            "fixture:",
            "https://example.test",
            "fixture-principal",
        )

    writer.write.assert_called_once_with(
        b'fixture:{"kind": "startup_error", "id": 0}\n'
    )
    writer.flush.assert_called_once_with()
    read.assert_not_called()
    assert len(projects) == 1
    assert projects[0].name == "project" and not projects[0].parent.exists()
