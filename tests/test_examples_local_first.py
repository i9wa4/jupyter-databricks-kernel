"""The local-first example folder is chosen as the project root."""

from __future__ import annotations

import shutil
import tomllib
from pathlib import Path

import pytest

from jupyter_databricks_kernel.config import Config
from jupyter_databricks_kernel.serverless_poc import Snapshot
from jupyter_databricks_kernel.sync import FileSync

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
