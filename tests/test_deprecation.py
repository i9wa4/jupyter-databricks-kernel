"""Tests for the Python 3.11 deprecation warning."""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
import warnings
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from jupyter_databricks_kernel import runner
from jupyter_databricks_kernel._deprecation import warn_if_python_311
from jupyter_databricks_kernel.kernel import DatabricksKernel

PY311 = (3, 11, 9, "final", 0)
PY312 = (3, 12, 0, "final", 0)
PY313 = (3, 13, 0, "final", 0)


def _make_kernel() -> DatabricksKernel:
    """Create a kernel with mocked config and output."""
    with patch("jupyter_databricks_kernel.kernel.Config") as mock_config_class:
        mock_config_class.load.return_value = MagicMock()
        kernel = DatabricksKernel()
    kernel.iopub_socket = MagicMock()
    kernel.send_response = MagicMock()
    kernel.execution_count = 1
    return kernel


def _notice_calls(kernel: DatabricksKernel) -> list[str]:
    """Return the stderr texts of the FutureWarning notices the kernel sent."""
    send_response: MagicMock = kernel.send_response  # type: ignore[assignment]
    notices: list[str] = []
    for call in send_response.call_args_list:
        if call.args[1] == "stream" and "FutureWarning" in call.args[2]["text"]:
            assert call.args[2]["name"] == "stderr"
            notices.append(call.args[2]["text"])
    return notices


def test_warns_on_python_311(monkeypatch: pytest.MonkeyPatch) -> None:
    """Python 3.11 triggers a FutureWarning that names v2.0 and Q1 2027."""
    monkeypatch.setattr(sys, "version_info", PY311)

    with pytest.warns(FutureWarning, match=r"v2\.0.*Q1 2027"):
        warn_if_python_311()


@pytest.mark.parametrize("version_info", [PY312, PY313])
def test_does_not_warn_on_python_312_or_later(
    monkeypatch: pytest.MonkeyPatch, version_info: tuple[int, int, int, str, int]
) -> None:
    """Python 3.12 and 3.13 emit no warning."""
    monkeypatch.setattr(sys, "version_info", version_info)

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        warn_if_python_311()


def test_error_filter_does_not_raise_and_logs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """-W error must not crash startup; the message is logged instead."""
    monkeypatch.setattr(sys, "version_info", PY311)

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        with caplog.at_level(logging.WARNING):
            warn_if_python_311()

    assert any("ends in v2.0" in record.message for record in caplog.records)


def test_warning_is_attributed_to_the_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """stacklevel=2 attributes the warning to the calling module."""
    monkeypatch.setattr(sys, "version_info", PY311)

    with pytest.warns(FutureWarning) as recorded:
        warn_if_python_311()

    record = next(r for r in recorded if issubclass(r.category, FutureWarning))
    assert record.filename == __file__


def test_kernel_startup_calls_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    """DatabricksKernel.__init__ calls warn_if_python_311."""
    with patch("jupyter_databricks_kernel.kernel.warn_if_python_311") as mock_warn:
        _make_kernel()

    mock_warn.assert_called_once_with(for_notebook=True)


def test_runner_startup_calls_warning() -> None:
    """The runner CLI dispatch calls warn_if_python_311 first."""
    sentinel = RuntimeError("stop after warning")
    with (
        patch.object(runner, "warn_if_python_311", side_effect=sentinel) as mock_warn,
        pytest.raises(RuntimeError, match="stop after warning"),
    ):
        runner._cli_dispatch()

    mock_warn.assert_called_once_with()


def test_kernel_shows_notice_once_on_python_311(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On 3.11 the first cell shows the notice on stderr; later cells do not."""
    monkeypatch.setattr(sys, "version_info", PY311)
    with pytest.warns(FutureWarning):
        kernel = _make_kernel()
    kernel._initialize = MagicMock(return_value=False)  # type: ignore[method-assign]

    asyncio.run(kernel.do_execute("1 + 1", False))
    asyncio.run(kernel.do_execute("2 + 2", False))

    notices = _notice_calls(kernel)
    assert len(notices) == 1
    assert "ends in v2.0" in notices[0]


def test_silent_cell_neither_shows_nor_clears_the_notice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A silent cell sends no notice and keeps it for the next visible cell."""
    monkeypatch.setattr(sys, "version_info", PY311)
    with pytest.warns(FutureWarning):
        kernel = _make_kernel()
    kernel._initialize = MagicMock(return_value=False)  # type: ignore[method-assign]

    asyncio.run(kernel.do_execute("1 + 1", True))
    assert _notice_calls(kernel) == []

    asyncio.run(kernel.do_execute("2 + 2", False))
    asyncio.run(kernel.do_execute("3 + 3", False))
    assert len(_notice_calls(kernel)) == 1


def test_kernel_shows_no_notice_on_python_312(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On 3.12 no notice is shown in the notebook."""
    monkeypatch.setattr(sys, "version_info", PY312)
    kernel = _make_kernel()
    kernel._initialize = MagicMock(return_value=False)  # type: ignore[method-assign]

    asyncio.run(kernel.do_execute("1 + 1", False))

    assert _notice_calls(kernel) == []


@pytest.mark.parametrize(
    ("filter_action", "expected_notices"),
    [("ignore", 0), ("default", 1), ("error", 0)],
)
def test_notebook_respects_python_warning_filter(
    monkeypatch: pytest.MonkeyPatch, filter_action: str, expected_notices: int
) -> None:
    monkeypatch.setattr(sys, "version_info", PY311)
    with warnings.catch_warnings(record=True) as startup:
        warnings.simplefilter(filter_action, FutureWarning)
        kernel = _make_kernel()
        kernel._initialize = MagicMock(return_value=False)  # type: ignore[method-assign]
        asyncio.run(kernel.do_execute("1", silent=True))
        assert _notice_calls(kernel) == []
        asyncio.run(kernel.do_execute("2", silent=False))
        asyncio.run(kernel.do_execute("3", silent=False))

    assert len(startup) == expected_notices
    assert len(_notice_calls(kernel)) == expected_notices


@pytest.mark.parametrize(
    ("filter_action", "expected_notices"),
    [("default", 1), ("once", 1), ("always", 2)],
)
def test_notebook_retains_warning_repeat_rules(
    monkeypatch: pytest.MonkeyPatch, filter_action: str, expected_notices: int
) -> None:
    monkeypatch.setattr(sys, "version_info", PY311)
    with warnings.catch_warnings(record=True) as startup:
        warnings.simplefilter(filter_action, FutureWarning)
        kernels = [_make_kernel(), _make_kernel()]

    for kernel in kernels:
        kernel._initialize = MagicMock(return_value=False)  # type: ignore[method-assign]
        asyncio.run(kernel.do_execute("1", silent=False))

    assert len(startup) == expected_notices
    assert sum(len(_notice_calls(kernel)) for kernel in kernels) == expected_notices


def test_notebook_respects_pythonwarnings_in_subprocess() -> None:
    script = """
import asyncio
import sys
from unittest.mock import MagicMock, patch
from jupyter_databricks_kernel.kernel import DatabricksKernel

with (
    patch.object(sys, "version_info", (3, 11, 9, "final", 0)),
    patch("jupyter_databricks_kernel.kernel.Config"),
):
    kernel = DatabricksKernel()
kernel.iopub_socket = MagicMock()
kernel.send_response = MagicMock()
kernel._initialize = MagicMock(return_value=False)
asyncio.run(kernel.do_execute("1", silent=False))
notices = kernel.send_response.call_args_list
assert not any("FutureWarning" in str(call) for call in notices)
"""
    # The child receives only the fixed interpreter and inline test fixture.
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-B", "-c", script],
        env={
            **os.environ,
            "PYTHONWARNINGS": "ignore::FutureWarning",
            "JUPYTER_DATABRICKS_KERNEL_BACKEND": "classic",
        },
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert "Python 3.11 support in jupyter-databricks-kernel" not in result.stderr


def test_serverless_notice_reaches_first_visible_cell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "version_info", PY311)
    monkeypatch.setenv("JUPYTER_DATABRICKS_KERNEL_BACKEND", "serverless-ssh")
    with (
        patch("jupyter_databricks_kernel.kernel.ServerlessSSHExecutor") as backend,
        pytest.warns(FutureWarning),
    ):

        async def execute(code, *, on_progress, include_table):
            if on_progress is not None:
                on_progress("Fixture progress")
            return {"value": "42"}

        backend.return_value.execute = AsyncMock(side_effect=execute)
        kernel = _make_kernel()

    asyncio.run(kernel.do_execute("42", silent=True))
    assert _notice_calls(kernel) == []
    asyncio.run(kernel.do_execute("42", silent=False))
    asyncio.run(kernel.do_execute("42", silent=False))

    assert len(_notice_calls(kernel)) == 1
    assert backend.return_value.execute.await_count == 3
    assert isinstance(kernel.send_response, MagicMock)
    kinds = [call.args[1] for call in kernel.send_response.call_args_list]
    assert kinds.index("clear_output") < kinds.index("stream")
