"""Acceptance checks for the standard Jupyter execute command."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import nbformat
import pytest

from tests.test_serverless_ssh_kernel import Project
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
                *(["--NbClientApp.log_level=DEBUG"] if bad_sync else []),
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
    # nbclient logs the protocol error at DEBUG when the traceback is empty.
    assert "Serverless SSH sync readback failed before cell dispatch" in run.stderr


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
