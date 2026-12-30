"""Standard-library frame handling for the Python process launched over SSH."""

from __future__ import annotations

import ast
import base64
import binascii
import hashlib
import importlib
import importlib.util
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
from typing import Any, TypedDict, TypeGuard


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
    root: Path, owned: dict[str, int], files: dict[str, bytes], expected: str
) -> None:
    if snapshot_digest(files) != expected:
        raise ValueError("Invalid snapshot digest")
    for name in owned.keys() - files.keys():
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
        if target.suffix == ".py":
            # -B prevents writes, but reload can still read existing bytecode.
            cache = Path(importlib.util.cache_from_source(str(target)))
            if (
                cache.is_relative_to(root)
                and cache.relative_to(root).as_posix() not in files
                and cache.parent.resolve() == cache.parent
                and cache.is_file()
            ):
                cache.unlink(missing_ok=True)
    readback = {name: _target(root, name).read_bytes() for name in files}
    if snapshot_digest(readback) != expected:
        raise ValueError("Project file readback differs")
    if any(_target(root, name).exists() for name in owned.keys() - files.keys()):
        raise ValueError("Removed project file still exists")
    owned.clear()
    owned.update((name, len(data)) for name, data in files.items())


def _verify_project(root: Path, owned: dict[str, int], expected: str) -> bool:
    # Re-read owned files instead of trusting the last successful transfer.
    readback = {}
    for name, size in owned.items():
        target = _target(root, name)
        if not target.is_file():
            return False
        try:
            with target.open("rb") as handle:
                data = handle.read(size + 1)
        except FileNotFoundError:
            return False
        if len(data) != size:
            return False
        readback[name] = data
    return snapshot_digest(readback) == expected


OUTPUT_LIMIT = 512 * 1024
FRAME_LIMIT = 8 * 1024 * 1024
# An error contains five variable-sized fields. Leave space for the fixed
# envelope, JSON separators, protocol marker and newline.
ENCODED_FIELD_LIMIT = (FRAME_LIMIT - 8192) // 5
TRUNCATED = "\n[Serverless SSH result truncated]"
TABLE_ROWS = 50
TABLE_COLUMNS = 20
TABLE_HEADING_CHARS = 120
TABLE_CELL_CHARS = 200
TABLE_JSON_BYTES = 96 * 1024


class TablePreview(TypedDict):
    columns: list[str]
    rows: list[list[str]]
    total_rows: int
    total_columns: int
    truncated: bool


def _table_json_bytes(value: object) -> int:
    # The worker uses this same ASCII JSON encoding in the surrounding frame.
    return len(json.dumps(value, ensure_ascii=True))


def is_table_preview(value: object) -> TypeGuard[TablePreview]:
    """Validate untrusted optional table data without interpreting markup."""
    if type(value) is not dict or value.keys() != {
        "columns",
        "rows",
        "total_rows",
        "total_columns",
        "truncated",
    }:
        return False
    columns, rows = value["columns"], value["rows"]
    total_rows, total_columns = value["total_rows"], value["total_columns"]
    if (
        type(value["truncated"]) is not bool
        or type(columns) is not list
        or len(columns) > TABLE_COLUMNS
        or type(rows) is not list
        or len(rows) > TABLE_ROWS
        or type(total_rows) is not int
        or not len(rows) <= total_rows <= sys.maxsize
        or type(total_columns) is not int
        or not len(columns) <= total_columns <= sys.maxsize
        or (total_rows > 0 and not rows)
        or (total_columns > 0 and not columns)
        or (
            not value["truncated"]
            and (len(rows), len(columns)) != (total_rows, total_columns)
        )
        or any(
            type(label) is not str or len(label) > TABLE_HEADING_CHARS
            for label in columns
        )
    ):
        return False
    if any(
        type(row) is not list
        or len(row) != len(columns)
        or any(type(cell) is not str or len(cell) > TABLE_CELL_CHARS for cell in row)
        for row in rows
    ):
        return False
    return _table_json_bytes(value) <= TABLE_JSON_BYTES


def _fit_table_json(preview: TablePreview) -> TablePreview | None:
    if _table_json_bytes(preview) <= TABLE_JSON_BYTES:
        return preview

    rows = preview["rows"]
    preview["rows"] = []
    preview["truncated"] = True
    size = _table_json_bytes(preview)
    if size > TABLE_JSON_BYTES:
        return None
    for row in rows:
        # Appending to the nested array adds exactly this row and a separator.
        size += _table_json_bytes(row) + (2 if preview["rows"] else 0)
        if size > TABLE_JSON_BYTES:
            break
        preview["rows"].append(row)
    return preview if preview["rows"] or not preview["total_rows"] else None


def _dataframe_preview(value: Any) -> TablePreview | None:
    try:
        pandas = sys.modules.get("pandas")
        if pandas is None or type(value) is not getattr(pandas, "DataFrame", None):
            return None
        height, width = value.shape
        truncated = height > TABLE_ROWS or width > TABLE_COLUMNS

        def text(cell: object, limit: int) -> str:
            nonlocal truncated
            if pandas.api.types.is_scalar(cell) and pandas.isna(cell):
                return ""
            rendered = str(cell)
            if len(rendered) > limit:
                truncated = True
                return rendered[: limit - 1] + "…"
            return rendered

        frame = value.iloc[:TABLE_ROWS, :TABLE_COLUMNS]
        columns = [text(label, TABLE_HEADING_CHARS) for label in frame.columns]
        rows = (
            [
                [text(cell, TABLE_CELL_CHARS) for cell in row]
                for row in frame.itertuples(index=False, name=None)
            ]
            if columns
            else [[] for _ in range(min(height, TABLE_ROWS))]
        )
        return _fit_table_json(
            {
                "columns": columns,
                "rows": rows,
                "total_rows": height,
                "total_columns": width,
                "truncated": truncated,
            }
        )
    except Exception:
        # Optional formatting failures leave the plain result available.
        return None


_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_PNG_MAX_BYTES = 256 * 1024
_PNG_MAX_DIMENSION = 2048


def _valid_png_header(data: bytes) -> bool:
    if not 33 <= len(data) <= _PNG_MAX_BYTES:
        return False
    if not data.startswith(_PNG_SIGNATURE + b"\x00\x00\x00\rIHDR"):
        return False
    width = int.from_bytes(data[16:20], "big")
    height = int.from_bytes(data[20:24], "big")
    return 1 <= width <= _PNG_MAX_DIMENSION and 1 <= height <= _PNG_MAX_DIMENSION


def is_png_preview(value: object) -> bool:
    """Check the bounded wire representation and PNG header."""
    if type(value) is not str or len(value) > 4 * ((_PNG_MAX_BYTES + 2) // 3):
        return False
    try:
        return _valid_png_header(base64.b64decode(value, validate=True))
    except (ValueError, binascii.Error):
        return False


def _png_preview(value: object) -> str | None:
    try:
        module = sys.modules.get("IPython.core.display")
        if module is None or type(value) is not vars(module).get("Image"):
            return None
        fields = vars(value)
        data = fields.get("data")
        image_format = fields.get("format")
        if (
            fields.get("embed") is not True
            or type(image_format) is not str
            or image_format != "png"
            or fields.get("filename") is not None
            or fields.get("url") is not None
            or type(data) is not bytes
            or not _valid_png_header(data)
        ):
            return None
        return base64.b64encode(data).decode("ascii")
    except Exception:
        return None


def _encode_frame(marker: str, payload: dict[str, Any]) -> bytes:
    frame = (marker + json.dumps(payload, ensure_ascii=True) + "\n").encode()
    if len(frame) > FRAME_LIMIT and "image_png" in payload:
        payload = {key: value for key, value in payload.items() if key != "image_png"}
        frame = (marker + json.dumps(payload, ensure_ascii=True) + "\n").encode()
    if len(frame) > FRAME_LIMIT and "table" in payload:
        payload = {key: value for key, value in payload.items() if key != "table"}
        frame = (marker + json.dumps(payload, ensure_ascii=True) + "\n").encode()
    if len(frame) > FRAME_LIMIT:
        raise ValueError("Serverless SSH frame is too large")
    return frame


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


def _execute_cell(
    code: str, namespace: dict[str, Any], *, include_table: bool = False
) -> dict[str, Any]:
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
                plain = _bounded_text(repr(value))
                table = _dataframe_preview(value) if include_table else None
                reply: dict[str, Any] = {"value": plain}
                if table is not None:
                    reply["table"] = table
                elif include_table and (image := _png_preview(value)) is not None:
                    reply["image_png"] = image
                return reply
    except (Exception, SystemExit, KeyboardInterrupt) as error:
        return {
            "error": {
                "ename": _bounded_text(type(error).__name__),
                "evalue": _bounded_text(str(error)),
                "traceback": _bounded_traceback(traceback.format_exception(error)),
            }
        }
    return {}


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


def _evaluate(
    code: str, namespace: dict[str, Any], null_fd: int, *, include_table: bool = False
) -> dict[str, Any]:
    # Anonymous regular files also accept inherited child writes without blocking
    # the child on a pipe or joining child bytes to a protocol frame.
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        try:
            os.dup2(null_fd, 0)
            os.dup2(stdout.fileno(), 1)
            os.dup2(stderr.fileno(), 2)
            with _program_stream(1) as out, _program_stream(2) as err:
                with redirect_stdout(out), redirect_stderr(err):
                    reply = _execute_cell(code, namespace, include_table=include_table)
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
    DatabricksSession = importlib.import_module("databricks.connect").DatabricksSession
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
        writer.write(_encode_frame(marker, {"kind": kind, "id": request_id, **payload}))
        writer.flush()

    with tempfile.TemporaryDirectory(prefix="jupyter-databricks-ssh-") as folder:
        root = (Path(folder) / "project").resolve()
        root.mkdir()
        ownership = root.lstat()
        paths = tuple(entry for entry in sys.path if entry)
        _restore_project(root, ownership, paths)
        owned: dict[str, int] = {}
        synced = False
        try:
            spark = _spark(host, principal_id)
        except Exception:
            send("startup_error", 0)
            return
        namespace = {"__name__": "__main__", "spark": spark}
        ready_published = False
        try:
            send("ready", 0)
            ready_published = True
            for line in reader:
                request = json.loads(line)
                request_id = request["id"]
                if request["kind"] == "sync":
                    synced = False
                    try:
                        _restore_project(root, ownership, paths)
                        expected = request["digest"]
                        if "files" in request:
                            files = {
                                name: base64.b64decode(data, validate=True)
                                for name, data in request["files"].items()
                            }
                            _sync_project(root, owned, files, expected)
                        elif not _verify_project(root, owned, expected):
                            send("sync_needed", request_id)
                            continue
                        importlib.invalidate_caches()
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
                        **_evaluate(
                            request["code"],
                            namespace,
                            null_fd,
                            include_table=request.get("include_table") is True,
                        ),
                    )
                else:
                    return
        finally:
            try:
                spark.stop()
            except Exception:
                if ready_published:
                    raise
                # Preserve the readiness error that triggered cleanup.


if __name__ == "__main__":
    signal.signal(signal.SIGHUP, _disconnect)
    signal.signal(signal.SIGTERM, _disconnect)
    try:
        main()
    except _Disconnected:
        pass
