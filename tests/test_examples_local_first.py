"""The local-first example folder is chosen as the project root."""

from __future__ import annotations

import shutil
import time
import tomllib
from pathlib import Path

import nbformat
import pytest
from jupyter_client import KernelManager

from jupyter_databricks_kernel.config import Config
from jupyter_databricks_kernel.serverless_poc import Snapshot
from jupyter_databricks_kernel.sync import FileSync
from tests.test_jupyter_execute import FAKE_RANGE
from tests.test_serverless_ssh_kernel import Project, _cell_iopub, _shell_reply
from tests.test_serverless_ssh_kernel import project as project

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "local-first"
SAMPLE_FILES = {
    "analysis.ipynb",
    "pyproject.toml",
    "src/candidate/inputs/transform.py",
}


def selection(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path | None, set[str]]:
    """Return the project root and the selected files."""
    monkeypatch.chdir(project)
    config = Config.load(load_classic=False)
    snapshot = Snapshot.capture(FileSync(config, "local-first-test"))
    return config.base_path, set(snapshot.files)


def parent_project(tmp_path: Path) -> Path:
    """Create a parent folder with its own pyproject.toml and other files."""
    parent = tmp_path / "parent"
    parent.mkdir()
    (parent / "pyproject.toml").write_text(
        '[tool.jupyter-databricks-kernel.sync]\nexclude = ["*.ipynb"]\n'
    )
    (parent / "other.txt").write_text("not part of the sample\n")
    return parent


def test_sample_holds_only_its_three_files() -> None:
    found = {
        path.relative_to(EXAMPLE).as_posix()
        for path in EXAMPLE.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    }

    assert found == SAMPLE_FILES
    # A comment-only file must parse like an empty one.
    assert tomllib.loads((EXAMPLE / "pyproject.toml").read_text()) == {}


def test_sample_folder_is_the_project_below_another_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = parent_project(tmp_path) / "project"
    shutil.copytree(EXAMPLE, project, ignore=shutil.ignore_patterns("__pycache__"))

    base_path, files = selection(project, monkeypatch)

    assert base_path == project.resolve()
    assert files == SAMPLE_FILES


def test_parent_project_wins_without_the_sample_pyproject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = parent_project(tmp_path)
    project = parent / "project"
    shutil.copytree(EXAMPLE, project, ignore=shutil.ignore_patterns("__pycache__"))
    (project / "pyproject.toml").unlink()

    base_path, files = selection(project, monkeypatch)

    assert base_path == parent.resolve()
    assert "other.txt" in files


def test_copied_notebook_reloads_a_module_in_one_kernel(
    project: Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run the shared notebook in one kernel and reload its edited module."""
    shutil.copytree(
        EXAMPLE,
        project.root,
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    outside_config = tmp_path / "outside-config"
    shutil.move(project.root / "user-config", outside_config)
    project.env["XDG_CONFIG_HOME"] = str(outside_config)
    project.env["PYTHONDONTWRITEBYTECODE"] = "1"
    (tmp_path / "pyproject.toml").write_text(
        '[tool.jupyter-databricks-kernel.sync]\nexclude = ["*.ipynb"]\n'
    )
    assert selection(project.root, monkeypatch) == (
        project.root.resolve(),
        SAMPLE_FILES,
    )

    fake_spark = Path(project.env["TEST_SSH_FIXTURES"]) / "databricks/connect.py"
    with fake_spark.open("a") as stream:
        stream.write(FAKE_RANGE)
    notebook = nbformat.read(project.root / "analysis.ipynb", as_version=4)
    cells = [cell.source for cell in notebook.cells if cell.cell_type == "code"]
    first, second = cells
    manager = KernelManager(kernel_name="databricks-serverless-ssh")
    manager.start_kernel(cwd=str(project.root), env=project.env)
    client = manager.client()
    client.start_channels()

    def stdout(code: str) -> str:
        request = client.execute(code)
        messages = _cell_iopub(client, request)
        reply = _shell_reply(client, request, "execute_reply", time.monotonic() + 5)
        assert reply["content"]["status"] == "ok", reply["content"]
        return "".join(
            msg["content"]["text"]
            for msg in messages
            if msg["msg_type"] == "stream" and msg["content"]["name"] == "stdout"
        )

    try:
        client.wait_for_ready(timeout=15)
        assert "imported_value=42" in stdout(first)
        expected = {
            "worker_reused=true",
            "retained_value=42",
            "spark_rows=5",
            "spark_sum=15",
        }
        assert expected <= set(stdout(second).splitlines())

        module = project.root / "src/candidate/inputs/transform.py"
        module.write_bytes(b"VALUE = 43\n")
        assert (
            stdout(
                "assert (project / values_origin).read_bytes() == b'VALUE = 43\\n'\n"
                "from candidate.inputs import transform as stale\n"
                "print(stale.VALUE)"
            ).strip()
            == "42"
        )
        assert (
            stdout(
                "import importlib\n"
                "importlib.reload(values)\n"
                "from candidate.inputs.transform import VALUE as reloaded\n"
                "assert values.VALUE == reloaded == 43\n"
                "assert retained_value == 42 and os.getpid() == worker_pid\n"
                "ids = spark.range(1, 6)\n"
                "counts = ids.selectExpr('count(*) AS n', 'sum(id) AS total')\n"
                "row = counts.collect()[0]\n"
                "assert (row['n'], row['total']) == (5, 15)\n"
                "print(reloaded)"
            ).strip()
            == "43"
        )
    finally:
        try:
            manager.shutdown_kernel(now=False)
        finally:
            client.stop_channels()

    assert sum("worker" in event for event in project.events()) == 1
