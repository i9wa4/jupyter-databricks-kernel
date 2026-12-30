"""Acceptance checks for the standard Jupyter execute command."""

from __future__ import annotations

import inspect
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from queue import Empty

import nbformat
import pytest
from jupyter_client import KernelManager

from tests.test_examples_table_exporter import FakeDataFrame, FakeSpark, FakeWriter
from tests.test_serverless_ssh_kernel import Project, _cell_iopub, _shell_reply
from tests.test_serverless_ssh_kernel import project as project

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/serverless-ssh-file-sync"

FAKE_RANGE = """
def _range(self, start, stop):
    values = range(start, stop)

    class Rows:
        def selectExpr(self, *expressions):
            assert expressions == ("count(*) AS n", "sum(id) AS total")
            return self

        def collect(self):
            return [{"n": len(values), "total": sum(values)}]

    return Rows()

Builder.range = _range
"""


def test_serverless_jupyter_execute_output_and_failures(
    project: Project, tmp_path: Path
) -> None:
    fixture = Path(project.env["TEST_SSH_FIXTURES"]) / "databricks/connect.py"
    with fixture.open("a") as stream:
        stream.write(FAKE_RANGE)

    source = project.root / "file-sync.ipynb"
    shutil.copyfile(EXAMPLE / source.name, source)
    shutil.copytree(EXAMPLE / "src", project.root / "src")
    module = project.root / "src/candidate/inputs/values.py"
    input_bytes = source.read_bytes()
    output_dir = tmp_path / "outputs"
    output_dir.mkdir()

    bin_dir = Path(sys.executable).parent
    fake_cli = project.audit.parent / "databricks"
    jupyter = bin_dir / "jupyter"

    def execute(
        case: str, *, bad_sync: bool = False
    ) -> tuple[subprocess.CompletedProcess[str], Path, list[str]]:
        relative_output = f"../outputs/{case}"
        output = (source.parent / relative_output).with_suffix(".ipynb").resolve()
        assert output.parent == output_dir.resolve()
        assert not output.is_relative_to(project.root.resolve())
        assert not output.exists()
        launch_env = dict(project.env)
        if bad_sync:
            launch_env["TEST_BAD_SYNC"] = "1"
        databricks = shutil.which("databricks", path=launch_env["PATH"])
        assert databricks is not None
        assert Path(databricks).resolve() == fake_cli.resolve(strict=True)
        before = len(project.events())
        # The cached executable and synthetic test arguments are fixed here.
        run = subprocess.run(  # noqa: S603
            [
                str(jupyter),
                "execute",
                source.name,
                "--kernel_name=databricks-serverless-ssh",
                f"--output={relative_output}",
                "--timeout=30",
                "--startup_timeout=30",
            ],
            cwd=project.root,
            env=launch_env,
            check=False,
            capture_output=True,
            text=True,
            timeout=90,
        )
        assert source.read_bytes() == input_bytes
        attempt = project.events()[before:]
        sent = [event["sent"] for event in attempt if "sent" in event]
        return run, output, sent

    run, output, sent = execute("success")
    assert run.returncode == 0, run.stderr
    assert output.is_file()
    assert sent.count("execute") == 2
    cells = nbformat.read(output, as_version=4).cells
    assert len(cells) == 2
    stdout = [
        "".join(
            item.text
            for item in cell.outputs
            if item.output_type == "stream" and item.name == "stdout"
        )
        for cell in cells
    ]
    assert "imported_value=42" in stdout[0]
    assert {
        "worker_reused=true",
        "retained_value=42",
        "spark_rows=5",
        "spark_sum=15",
    } <= (set(stdout[1].splitlines()))

    original_module = module.read_bytes()
    module.write_text('raise ValueError("synthetic saved-module error")\n')
    run, output, sent = execute("known-error")
    assert run.returncode == 1
    assert "ValueError: synthetic saved-module error" in run.stderr
    assert not output.exists()
    assert sent.count("execute") == 1

    module.write_bytes(original_module)
    run, output, sent = execute("sync-error", bad_sync=True)
    assert run.returncode == 1
    assert not output.exists()
    assert sent == ["sync"]
    assert "CellExecutionError" in run.stderr
    assert "Serverless SSH sync readback failed before cell dispatch" in run.stderr


def test_serverless_sync_error_survives_failed_progress_clear(
    project: Project, tmp_path: Path
) -> None:
    injection = tmp_path / "injection"
    injection.mkdir()
    attempted = injection / "clear-attempted"
    # Load the fault only in the fixture subprocess environment.
    (injection / "sitecustomize.py").write_text(
        """
import os
from pathlib import Path
from jupyter_client.session import Session

send = Session.send

def fail_first_clear(self, stream, msg_or_type, *args, **kwargs):
    if msg_or_type == "clear_output":
        marker = Path(os.environ["TEST_CLEAR_ATTEMPT"])
        if not marker.exists():
            marker.touch(exist_ok=False)
            raise RuntimeError("synthetic IOPub clear send failure")
    return send(self, stream, msg_or_type, *args, **kwargs)

Session.send = fail_first_clear
"""
    )
    launch_env = dict(project.env, TEST_BAD_SYNC="1", TEST_CLEAR_ATTEMPT=str(attempted))
    pythonpath = [str(injection)]
    if inherited := launch_env.get("PYTHONPATH"):
        pythonpath.append(inherited)
    launch_env["PYTHONPATH"] = os.pathsep.join(pythonpath)
    databricks = shutil.which("databricks", path=launch_env["PATH"])
    assert databricks is not None
    assert Path(databricks).resolve() == project.audit.with_name("databricks").resolve()

    manager = KernelManager(kernel_name="databricks-serverless-ssh")
    manager.start_kernel(cwd=str(project.root), env=launch_env)
    client = manager.client()
    try:
        client.start_channels()
        client.wait_for_ready(timeout=15)
        request = client.execute("raise AssertionError('must not dispatch')")
        messages = _cell_iopub(client, request)
        assert attempted.is_file()
        assert messages[2]["msg_type"] == "display_data"
        assert [event["sent"] for event in project.events() if "sent" in event] == [
            "sync"
        ]
        try:
            reply = _shell_reply(client, request, "execute_reply", time.monotonic() + 5)
        except Empty:
            pytest.fail("Missing execute_reply after injected clear_output failure")
        detail = "Serverless SSH sync readback failed before cell dispatch"
        assert reply["content"]["status"] == "error"
        assert reply["content"]["ename"] == "PoCError"
        assert reply["content"]["evalue"] == detail
        assert reply["content"]["traceback"] == [detail]
        errors = [msg["content"] for msg in messages if msg["msg_type"] == "error"]
        assert errors == [
            {"ename": "PoCError", "evalue": detail, "traceback": [detail]}
        ]
    finally:
        try:
            manager.shutdown_kernel(now=True)
        finally:
            client.stop_channels()


@pytest.mark.parametrize("debug", [False, True], ids=["default", "debug"])
def test_serverless_jupyter_execute_disconnect_after_dispatch(
    project: Project, tmp_path: Path, debug: bool
) -> None:
    source = project.root / "disconnect.ipynb"
    nbformat.write(
        nbformat.v4.new_notebook(
            cells=[
                nbformat.v4.new_code_cell("import os\nos._exit(0)"),
                nbformat.v4.new_code_cell(
                    'raise AssertionError("must not execute after disconnect")'
                ),
            ]
        ),
        source,
    )
    input_bytes = source.read_bytes()
    output = tmp_path / "disconnect-output.ipynb"
    fake_cli = project.audit.parent / "databricks"
    databricks = shutil.which("databricks", path=project.env["PATH"])
    assert databricks is not None
    assert Path(databricks).resolve() == fake_cli.resolve(strict=True)

    # The cached executable and synthetic test arguments are fixed here.
    run = subprocess.run(  # noqa: S603
        [
            str(Path(sys.executable).parent / "jupyter"),
            "execute",
            source.name,
            "--kernel_name=databricks-serverless-ssh",
            f"--output=../{output.stem}",
            "--timeout=30",
            "--startup_timeout=30",
            *(["--NbClientApp.log_level=DEBUG"] if debug else []),
        ],
        cwd=project.root,
        env=project.env,
        check=False,
        capture_output=True,
        text=True,
        timeout=90,
    )

    assert run.returncode == 1, run.stderr
    assert source.read_bytes() == input_bytes
    assert not output.exists()
    events = project.events()
    assert len([event for event in events if "cli" in event]) == 1
    assert [event["sent"] for event in events if "sent" in event] == [
        "sync",
        "execute",
    ]
    assert "CellExecutionError" in run.stderr
    # nbclient omits the structured protocol error from its default traceback.
    if debug:
        assert "UnknownExecution" in run.stderr
        assert "UNKNOWN after dispatch" in run.stderr
    else:
        assert "UnknownExecution" not in run.stderr
        assert "UNKNOWN after dispatch" not in run.stderr


@pytest.mark.parametrize("configured", [True, False], ids=["configured", "missing"])
def test_table_exporter_development_notebook(
    project: Project, tmp_path: Path, configured: bool
) -> None:
    example = EXAMPLE.parent / "table-exporter"
    for relative in ("common", "processors"):
        shutil.copytree(example / relative, project.root / relative)
    for relative in ("main.py", "pyproject.toml"):
        shutil.copyfile(example / relative, project.root / relative)

    original = (example / "development.ipynb").read_bytes()
    notebook = nbformat.reads(original, as_version=4)
    params, export = [cell for cell in notebook.cells if cell.cell_type == "code"]
    destination = "s3://synthetic-export-bucket/output"
    if configured:
        params.source = (
            params.source.replace('table_name = ""', 'table_name = "cat.schema.table"')
            .replace('output_path = ""', f"output_path = {destination!r}")
            .replace('file_format = "json"', 'file_format = "parquet"')
            .replace('where_clause = ""', 'where_clause = "id = 1"')
        )
    source = project.root / "development.ipynb"
    nbformat.write(notebook, source)
    input_bytes = source.read_bytes()

    fixture = Path(project.env["TEST_SSH_FIXTURES"]) / "databricks/connect.py"
    fixture.write_text("from __future__ import annotations\n" + fixture.read_text())
    with fixture.open("a") as stream:
        for fake in (FakeWriter, FakeDataFrame, FakeSpark):
            stream.write("\n" + inspect.getsource(fake))
        stream.write(
            """
import sys

_fixture_spark = FakeSpark()
_real_save = FakeWriter.save

def _record_save(self, destination):
    _real_save(self, destination)
    audit = Path(os.environ["TEST_SSH_AUDIT"])
    artifact = audit.with_name("synthetic-remote-export.json")
    source_module = Path(sys.modules["main"].__file__).relative_to(Path.cwd())
    artifact.write_text(json.dumps({
        "source_module": str(source_module),
        "table": _fixture_spark.table_name,
        "where": _fixture_spark.dataframe.where_clause,
        "writes": self.calls,
    }))

def _fixture_table(self, table_name):
    return _fixture_spark.table(table_name)

FakeWriter.save = _record_save
Builder.table = _fixture_table
"""
        )

    artifact = tmp_path / "synthetic-remote-export.json"
    output_dir = tmp_path / "outputs"
    output_dir.mkdir()
    output = output_dir / "executed.ipynb"
    # This uses the test's fake Databricks CLI and never contacts a workspace.
    run = subprocess.run(  # noqa: S603
        [
            str(Path(sys.executable).parent / "jupyter"),
            "execute",
            source.name,
            "--kernel_name=databricks-serverless-ssh",
            "--output=../outputs/executed",
            "--timeout=30",
            "--startup_timeout=30",
        ],
        cwd=project.root,
        env=project.env,
        check=False,
        capture_output=True,
        text=True,
        timeout=90,
    )

    assert source.read_bytes() == input_bytes
    assert (example / "development.ipynb").read_bytes() == original
    sent = [event["sent"] for event in project.events() if "sent" in event]
    assert sent[0] == "sync"
    if not configured:
        assert run.returncode == 1, run.stderr
        assert "Set table_name and output_path" in run.stderr
        assert sent.count("execute") == 1
        assert not artifact.exists()
        assert not output.exists()
        return

    assert run.returncode == 0, run.stderr
    assert sent.count("execute") == 2
    assert json.loads(artifact.read_text()) == {
        "source_module": "main.py",
        "table": "cat.schema.table",
        "where": "id = 1",
        "writes": [["format", "parquet"], ["mode", "overwrite"], ["save", destination]],
    }
    executed = nbformat.read(output, as_version=4)
    assert [cell.source for cell in executed.cells] == [
        cell.source for cell in notebook.cells
    ]
    assert executed.cells[-1].source == export.source
    assert executed.cells[-2].execution_count == 1
    assert executed.cells[-1].execution_count == 2
    assert executed.cells[-1].outputs[0].text == (
        f"Exported cat.schema.table to {destination} as parquet\n"
    )
