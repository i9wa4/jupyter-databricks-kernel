"""Local contract tests; these tests never contact Databricks."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from jupyter_databricks_kernel.config import Config, SyncConfig
from jupyter_databricks_kernel.serverless_poc import (
    Destination,
    PoCError,
    ServerlessPoC,
    UnknownExecution,
)


class MemoryWorkspace:
    host = "https://nonproduction.example.com"
    profile = "nonproduction"
    identity = "test@example.com"
    root = "/Users/test@example.com/serverless-poc"

    def __init__(self) -> None:
        self.files = {"sentinel.keep": b"sentinel:S\n"}
        self.fail_write_once = False
        self.fail_delete_once = False

    def inventory(self) -> set[str]:
        return set(self.files)

    def read(self, path: str) -> bytes:
        return self.files[path]

    def write(self, path: str, data: bytes, *, overwrite: bool) -> None:
        if not overwrite and path in self.files:
            raise FileExistsError(path)
        self.files[path] = data
        if self.fail_write_once:
            self.fail_write_once = False
            raise ConnectionError("acknowledgment lost after write")

    def delete(self, path: str) -> None:
        del self.files[path]
        if self.fail_delete_once:
            self.fail_delete_once = False
            raise ConnectionError("acknowledgment lost after delete")


class MemorySession:
    host = "https://nonproduction.example.com"
    profile = "nonproduction"
    identity = "test@example.com"
    session_id = "session-1"
    working_directory = "/Workspace/Users/test@example.com/serverless-poc"
    import_root = working_directory

    def __init__(self) -> None:
        self.namespace: dict[str, object] = {}
        self.codes: list[str] = []
        self.lose_reply_once = False

    def execute(self, code: str) -> object:
        self.codes.append(code)
        try:
            exec(code, self.namespace)  # noqa: S102 - local fake Python process
        except Exception as exc:
            return {"status": "error", "ename": type(exc).__name__}
        if self.lose_reply_once:
            self.lose_reply_once = False
            raise ConnectionError("SSH reply lost")
        return self.namespace.get("answer")


@pytest.fixture
def poc(tmp_path: Path) -> tuple[ServerlessPoC, MemoryWorkspace, MemorySession]:
    config = Config(base_path=tmp_path, sync=SyncConfig(source="."))
    workspace = MemoryWorkspace()
    session = MemorySession()
    destination = Destination(
        "https://nonproduction.example.com",
        "nonproduction",
        "test@example.com",
        "/Users/test@example.com/serverless-poc",
        "session-1",
    )
    runner = ServerlessPoC(
        config, destination, workspace, session, sentinel=b"sentinel:S\n"
    )
    return runner, workspace, session


def test_fixture_mirror_and_persistent_state(
    poc: tuple[ServerlessPoC, MemoryWorkspace, MemorySession], tmp_path: Path
) -> None:
    runner, workspace, session = poc
    a = tmp_path / "a.py"
    b = tmp_path / "b.txt"
    a.write_bytes(b"VALUE = 'A0'\n")
    b.write_bytes(b"note=B0\n")
    assert runner.execute("x=41") is None
    assert workspace.files["a.py"] == b"VALUE = 'A0'\n"
    assert workspace.files["b.txt"] == b"note=B0\n"

    c = tmp_path / "c.py"
    c.write_bytes(b"FLAG = 'C0'\n")
    a.write_bytes(b"VALUE = 'A1'\n")
    assert runner.execute("answer=x+1") == 42
    assert workspace.files["c.py"] == b"FLAG = 'C0'\n"
    assert workspace.files["a.py"] == b"VALUE = 'A1'\n"

    c.rename(tmp_path / "d.py")
    b.unlink()
    runner.execute("pass")
    assert "b.txt" not in workspace.files
    assert "c.py" not in workspace.files
    assert workspace.files["d.py"] == b"FLAG = 'C0'\n"

    (tmp_path / "d.py").unlink()
    (tmp_path / "excluded").mkdir()
    (tmp_path / "excluded" / "d.py").write_bytes(b"FLAG = 'C0'\n")
    runner.selector.config.sync.exclude.append("excluded/")
    runner.selector._pathspec = None
    runner.execute("pass")
    assert "d.py" not in workspace.files
    assert "excluded/d.py" not in workspace.files

    old_mtime = a.stat().st_mtime_ns
    a.write_bytes(b"VALUE = 'A2'\n")
    os.utime(a, ns=(old_mtime, old_mtime))
    runner.execute("pass")
    assert workspace.files["a.py"] == b"VALUE = 'A2'\n"

    stale = tmp_path / "stale.txt"
    stale.write_bytes(b"stale=T\n")
    runner.execute("pass")
    assert workspace.files["stale.txt"] == b"stale=T\n"
    stale.unlink()
    runner.execute("pass")
    assert set(workspace.files) == {"a.py", "sentinel.keep"}
    assert len(session.codes) == runner.submissions == 7


def test_excluding_owned_file_removes_remote_copy_without_deleting_local(
    poc: tuple[ServerlessPoC, MemoryWorkspace, MemorySession], tmp_path: Path
) -> None:
    runner, workspace, session = poc
    path = tmp_path / "d.py"
    content = b"FLAG = 'D0'\n"
    path.write_bytes(content)
    runner.execute("pass")
    assert workspace.files["d.py"] == content
    assert runner.manifest["d.py"] == content

    runner.selector.config.sync.exclude.append("d.py")
    runner.selector._pathspec = None
    runner.execute("pass")
    assert path.read_bytes() == content
    assert "d.py" not in workspace.files
    assert "d.py" not in runner.manifest
    assert session.codes == ["pass", "pass"]


def test_failed_sync_blocks_then_reconciles_one_submission(
    poc: tuple[ServerlessPoC, MemoryWorkspace, MemorySession], tmp_path: Path
) -> None:
    runner, workspace, session = poc
    (tmp_path / "a.py").write_bytes(b"VALUE = 'A0'\n")
    workspace.fail_write_once = True
    with pytest.raises(ConnectionError):
        runner.execute("x=41")
    assert runner.submissions == 0
    assert runner.journal is not None
    assert session.codes == []
    runner.execute("x=41")
    assert runner.journal is None
    assert runner.submissions == 1
    assert session.codes == ["x=41"]


def test_pre_dispatch_drift_and_identity_block(
    poc: tuple[ServerlessPoC, MemoryWorkspace, MemorySession], tmp_path: Path
) -> None:
    runner, workspace, session = poc
    (tmp_path / "a.py").write_bytes(b"VALUE = 'A0'\n")
    runner.execute("pass")
    workspace.files["a.py"] = b"outside edit\n"
    with pytest.raises(PoCError, match="drifted"):
        runner.execute("dangerous()")
    assert session.codes == ["pass"]
    workspace.files["a.py"] = b"VALUE = 'A0'\n"
    session.session_id = "other-session"
    with pytest.raises(PoCError, match="session"):
        runner.execute("dangerous()")
    assert runner.submissions == 1


def test_deleted_file_reconciles_after_lost_acknowledgment(
    poc: tuple[ServerlessPoC, MemoryWorkspace, MemorySession], tmp_path: Path
) -> None:
    runner, workspace, session = poc
    path = tmp_path / "stale.txt"
    path.write_bytes(b"stale=T\n")
    runner.execute("pass")
    path.unlink()
    workspace.fail_delete_once = True
    with pytest.raises(ConnectionError):
        runner.execute("x=41")
    assert runner.submissions == 1
    assert "stale.txt" not in workspace.files
    runner.execute("x=41")
    assert runner.submissions == 2
    assert session.codes == ["pass", "x=41"]


def test_two_consecutive_lost_acknowledgments_keep_original_journal(
    poc: tuple[ServerlessPoC, MemoryWorkspace, MemorySession], tmp_path: Path
) -> None:
    runner, workspace, session = poc
    stale = tmp_path / "stale.txt"
    stale.write_bytes(b"stale=T\n")
    runner.execute("pass")
    stale.unlink()
    (tmp_path / "new.txt").write_bytes(b"new=N\n")
    workspace.fail_write_once = True
    workspace.fail_delete_once = True
    with pytest.raises(ConnectionError):
        runner.execute("x=41")
    assert runner.journal is not None
    assert runner.journal.writes == ("new.txt",)
    with pytest.raises(ConnectionError):
        runner.execute("x=41")
    assert runner.journal is not None
    assert runner.journal.writes == ("new.txt",)
    assert runner.journal.deletes == ("stale.txt",)
    assert runner.submissions == 1
    runner.execute("x=41")
    assert set(workspace.files) == {"new.txt", "sentinel.keep"}
    assert runner.submissions == 2
    assert session.codes == ["pass", "x=41"]


def test_lost_acknowledgment_after_overwrite_reconciles(
    poc: tuple[ServerlessPoC, MemoryWorkspace, MemorySession], tmp_path: Path
) -> None:
    runner, workspace, session = poc
    a = tmp_path / "a.py"
    a.write_bytes(b"VALUE = 'A0'\n")
    runner.execute("pass")
    a.write_bytes(b"VALUE = 'A1'\n")
    workspace.fail_write_once = True
    with pytest.raises(ConnectionError):
        runner.execute("x=41")
    assert runner.submissions == 1
    assert workspace.files["a.py"] == b"VALUE = 'A1'\n"
    runner.execute("x=41")
    assert runner.submissions == 2
    assert session.codes == ["pass", "x=41"]


def test_post_dispatch_disconnect_is_unknown_without_replay(
    poc: tuple[ServerlessPoC, MemoryWorkspace, MemorySession], tmp_path: Path
) -> None:
    runner, _, session = poc
    (tmp_path / "a.py").write_bytes(b"VALUE = 'A0'\n")
    session.lose_reply_once = True
    with pytest.raises(UnknownExecution):
        runner.execute("x=41")
    assert session.namespace["x"] == 41
    with pytest.raises(UnknownExecution):
        runner.execute("x=41")
    assert runner.submissions == 1
    assert session.codes == ["x=41"]


def test_keyboard_interrupt_during_dispatch_is_unknown(
    poc: tuple[ServerlessPoC, MemoryWorkspace, MemorySession], tmp_path: Path
) -> None:
    runner, _, session = poc
    (tmp_path / "a.py").write_bytes(b"VALUE = 'A0'\n")
    with pytest.raises(KeyboardInterrupt):
        runner.execute("raise KeyboardInterrupt")
    with pytest.raises(UnknownExecution):
        runner.execute("x=41")
    assert runner.submissions == 1
    assert session.codes == ["raise KeyboardInterrupt"]


def test_user_code_exception_is_a_result_and_later_cells_run(
    poc: tuple[ServerlessPoC, MemoryWorkspace, MemorySession], tmp_path: Path
) -> None:
    runner, _, session = poc
    (tmp_path / "a.py").write_bytes(b"VALUE = 'A0'\n")
    assert runner.execute("raise ValueError('bad input')") == {
        "status": "error",
        "ename": "ValueError",
    }
    assert runner.execute("answer=42") == 42
    assert not runner.unknown
    assert session.codes == ["raise ValueError('bad input')", "answer=42"]


@pytest.mark.parametrize(
    ("host", "user", "root"),
    [
        ("http://nonproduction.example.com", "u", "/Users/u/project"),
        ("https://", "u", "/Users/u/project"),
        ("https://nonproduction.example.com", "u", "/Users/other/project"),
        ("https://nonproduction.example.com", "u", "/Users/u/../project"),
        ("https://nonproduction.example.com", "u", "/Users/u"),
        ("https://nonproduction.example.com", "u", "/Users/u/project/"),
    ],
)
def test_destination_rejects_unsafe_roots(host: str, user: str, root: str) -> None:
    with pytest.raises(ValueError):
        Destination(host, "profile", user, root, "session-1")


def test_rejects_symlink_and_credentials_before_upload(
    poc: tuple[ServerlessPoC, MemoryWorkspace, MemorySession], tmp_path: Path
) -> None:
    runner, workspace, session = poc
    (tmp_path / ".env").write_text("TOKEN=dummy\n")
    with pytest.raises(PoCError, match="credential"):
        runner.execute("pass")
    (tmp_path / ".env").unlink()
    (tmp_path / "linked.py").symlink_to(tmp_path / "actual.py")
    (tmp_path / "actual.py").write_text("x=1\n")
    with pytest.raises(PoCError, match="Symlink"):
        runner.execute("pass")
    assert set(workspace.files) == {"sentinel.keep"}
    assert session.codes == []
