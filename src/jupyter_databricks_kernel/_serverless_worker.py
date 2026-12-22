"""Standard-library frame handling for the Python process launched over SSH."""

from __future__ import annotations

import ast
import base64
import hashlib
import importlib
import io
import json
import os
import signal
import stat
import sys
import tempfile
import traceback
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path, PurePosixPath
from typing import Any


def snapshot_digest(files: dict[str, bytes]) -> str:
    """Identify the snapshot using the #562 name, size and bytes contract."""
    digest = hashlib.sha256()
    for name, data in sorted(files.items()):
        digest.update(name.encode("utf-8") + b"\0" + len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.hexdigest()


def _target(root: Path, name: str) -> Path:
    relative = PurePosixPath(name)
    if (
        relative.is_absolute()
        or ".." in relative.parts
        or not relative.parts
        or name != relative.as_posix()
        or "\\" in name
    ):
        raise ValueError("Invalid project path")
    target = root.joinpath(*relative.parts)
    if target.resolve() != target:
        raise ValueError("Project path crosses a symlink")
    return target


def _sync_project(
    root: Path, owned: set[str], files: dict[str, bytes], expected: str
) -> None:
    if snapshot_digest(files) != expected:
        raise ValueError("Invalid snapshot digest")
    for name in owned - files.keys():
        _target(root, name).unlink(missing_ok=True)
    for name, data in files.items():
        target = _target(root, name)
        if target.exists():
            if name not in owned or not target.is_file():
                raise ValueError("Project file conflicts with an unowned entry")
            if target.read_bytes() == data:
                continue
        target.parent.mkdir(exist_ok=True, parents=True)
        # Replace the directory entry, even when an owned file acquired hardlinks.
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as handle:
            staged = Path(handle.name)
            try:
                handle.write(data)
                handle.close()
                staged.replace(target)
            finally:
                staged.unlink(missing_ok=True)
    readback = {name: _target(root, name).read_bytes() for name in files}
    if snapshot_digest(readback) != expected:
        raise ValueError("Project file readback differs")
    if any(_target(root, name).exists() for name in owned - files.keys()):
        raise ValueError("Removed project file still exists")
    owned.clear()
    owned.update(files)
    importlib.invalidate_caches()


OUTPUT_LIMIT = 512 * 1024
FRAME_LIMIT = 8 * 1024 * 1024
# An error contains five variable-sized fields. Leave space for the fixed
# envelope, JSON separators, protocol marker and newline.
ENCODED_FIELD_LIMIT = (FRAME_LIMIT - 8192) // 5
TRUNCATED = "\n[Serverless SSH result truncated]"


def _bounded_text(text: str, limit: int = ENCODED_FIELD_LIMIT) -> str:
    # With ensure_ascii=True, a code point uses at most two escaped UTF-16 units.
    if len(text) <= (limit - 2) // 12 or (
        len(text) < limit and len(json.dumps(text)) <= limit
    ):
        return text
    candidate = text[:limit]
    low, high = 0, len(candidate)
    while low < high:
        middle = (low + high + 1) // 2
        if len(json.dumps(candidate[:middle] + TRUNCATED)) <= limit:
            low = middle
        else:
            high = middle - 1
    return candidate[:low] + TRUNCATED


def _bounded_traceback(lines: list[str]) -> list[str]:
    shortened = []
    marker_size = len(json.dumps(TRUNCATED))
    remaining = ENCODED_FIELD_LIMIT - marker_size - 4
    for line in lines:
        if remaining < marker_size:
            shortened.append(TRUNCATED)
            break
        bounded = _bounded_text(line, remaining)
        shortened.append(bounded)
        if bounded != line:
            break
        remaining -= len(json.dumps(bounded)) + 2
    return shortened


def _execute_cell(code: str, namespace: dict[str, Any]) -> dict[str, Any]:
    reply: dict[str, Any] = {}
    try:
        tree = ast.parse(code, filename="<jupyter-cell>")
        tail = None
        if tree.body and isinstance(tree.body[-1], ast.Expr):
            tail = tree.body[-1].value
            tree.body.pop()
        exec(compile(tree, "<jupyter-cell>", "exec"), namespace)  # noqa: S102
        if tail is not None:
            value = eval(  # noqa: S307 - evaluate the submitted Python cell
                compile(ast.Expression(tail), "<jupyter-cell>", "eval"), namespace
            )
            if value is not None:
                reply["value"] = _bounded_text(repr(value))
    except (Exception, SystemExit, KeyboardInterrupt) as error:
        reply["error"] = {
            "ename": _bounded_text(type(error).__name__),
            "evalue": _bounded_text(str(error)),
            "traceback": _bounded_traceback(traceback.format_exception(error)),
        }
    return reply


def _program_stream(fd: int) -> io.TextIOWrapper:
    return io.TextIOWrapper(
        os.fdopen(os.dup(fd), "wb", buffering=0),
        encoding="utf-8",
        errors="replace",
        write_through=True,
    )


def _read_output(fd: int) -> str:
    data = os.pread(fd, OUTPUT_LIMIT + 1, 0)
    suffix = "\n[Serverless SSH output truncated]\n" if len(data) > OUTPUT_LIMIT else ""
    return _bounded_text(data[:OUTPUT_LIMIT].decode(errors="replace") + suffix)


def _evaluate(code: str, namespace: dict[str, Any], null_fd: int) -> dict[str, Any]:
    # Anonymous regular files also accept inherited child writes without blocking
    # the child on a pipe or joining child bytes to a protocol frame.
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        try:
            os.dup2(null_fd, 0)
            os.dup2(stdout.fileno(), 1)
            os.dup2(stderr.fileno(), 2)
            with _program_stream(1) as out, _program_stream(2) as err:
                with redirect_stdout(out), redirect_stderr(err):
                    reply = _execute_cell(code, namespace)
        finally:
            for fd in (0, 1, 2):
                os.dup2(null_fd, fd)
        return {
            **reply,
            "stdout": _read_output(stdout.fileno()),
            "stderr": _read_output(stderr.fileno()),
        }


def _restore_project(
    root: Path, ownership: os.stat_result, paths: tuple[str, ...]
) -> None:
    current = root.lstat()
    if (
        not stat.S_ISDIR(current.st_mode)
        or (current.st_dev, current.st_ino) != (ownership.st_dev, ownership.st_ino)
        or root.resolve() != root
    ):
        raise ValueError("Owned project root is unavailable")
    src = root / "src"
    if src.resolve() != src:
        raise ValueError("Project import root crosses a symlink")
    os.chdir(root)
    sys.path = [str(root), str(src), *paths]


def _spark(host: str, principal_id: str) -> Any:
    from databricks.connect import DatabricksSession
    from databricks.sdk import WorkspaceClient
    from databricks.sdk.core import Config

    if (
        not os.environ.get("SSH_CONNECTION")
        or os.environ.get("DATABRICKS_REMOTE_ENV") != "1"
        or os.environ.get("DATABRICKS_HOST", "").rstrip("/").casefold() != host
        or not os.environ.get("DATABRICKS_TOKEN")
    ):
        raise RuntimeError("Unverified Serverless SSH environment")
    for name in (
        "DATABRICKS_CLUSTER_ID",
        "DATABRICKS_CONFIG_PROFILE",
        "DATABRICKS_CONFIG_FILE",
        "DATABRICKS_ACCOUNT_ID",
        "SPARK_REMOTE",
    ):
        os.environ.pop(name, None)
    config = Config(host=host, auth_type="pat", serverless_compute_id="auto")
    if config.cluster_id or config.host.rstrip("/").casefold() != host:
        raise RuntimeError("Unexpected Spark destination")
    principal = WorkspaceClient(config=config).current_user.me()
    if principal.active is not True or str(principal.id) != principal_id:
        raise RuntimeError("Unexpected Spark principal")
    return DatabricksSession.builder.sdkConfig(config).getOrCreate()


class _Disconnected(BaseException):
    """The session is closing because SSH sent a process signal."""


def _disconnect(_signal: int, _frame: Any) -> None:
    raise _Disconnected


def main() -> None:
    """Serve a connection's frames until EOF in a session-owned project."""
    marker, host, principal_id = sys.argv[1:]
    # os.dup returns non-inheritable descriptors. Rebind the inherited
    # standards before any SDK initialization or user code.
    with (
        os.fdopen(os.dup(0), "rb") as reader,
        os.fdopen(os.dup(1), "wb", buffering=0) as writer,
        open(os.devnull, "r+b") as null,
    ):
        for fd in (0, 1, 2):
            os.dup2(null.fileno(), fd)
        _serve(reader, writer, null.fileno(), marker, host, principal_id)


def _serve(
    reader: Any, writer: Any, null_fd: int, marker: str, host: str, principal_id: str
) -> None:
    def send(kind: str, request_id: int, **payload: Any) -> None:
        frame = json.dumps(
            {"kind": kind, "id": request_id, **payload}, ensure_ascii=True
        )
        writer.write((marker + frame + "\n").encode())
        writer.flush()

    with tempfile.TemporaryDirectory(prefix="jupyter-databricks-ssh-") as folder:
        root = (Path(folder) / "project").resolve()
        root.mkdir()
        ownership = root.lstat()
        paths = tuple(entry for entry in sys.path if entry)
        _restore_project(root, ownership, paths)
        owned: set[str] = set()
        synced = False
        try:
            spark = _spark(host, principal_id)
        except Exception:
            send("startup_error", 0)
            return
        namespace = {"__name__": "__main__", "spark": spark}
        send("ready", 0)
        try:
            for line in reader:
                request = json.loads(line)
                request_id = request["id"]
                if request["kind"] == "sync":
                    try:
                        _restore_project(root, ownership, paths)
                        files = {
                            name: base64.b64decode(data, validate=True)
                            for name, data in request["files"].items()
                        }
                        expected = request["digest"]
                        _sync_project(root, owned, files, expected)
                    except (OSError, RuntimeError, ValueError):
                        send("sync_error", request_id)
                        return
                    synced = True
                    send("synced", request_id, digest=expected)
                elif request["kind"] == "execute" and synced:
                    synced = False
                    try:
                        _restore_project(root, ownership, paths)
                    except (OSError, RuntimeError, ValueError):
                        send("not_dispatched", request_id)
                        return
                    send(
                        "result",
                        request_id,
                        **_evaluate(request["code"], namespace, null_fd),
                    )
                else:
                    return
        finally:
            spark.stop()


if __name__ == "__main__":
    signal.signal(signal.SIGHUP, _disconnect)
    signal.signal(signal.SIGTERM, _disconnect)
    try:
        main()
    except _Disconnected:
        pass
