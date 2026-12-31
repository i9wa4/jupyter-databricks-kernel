"""One framed Python session over the official Databricks SSH CLI."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import shlex
import signal
import subprocess
import threading
import uuid
from collections.abc import Callable
from concurrent.futures import Future
from contextvars import copy_context
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from ._serverless_worker import FRAME_LIMIT, is_png_preview, is_table_preview
from .config import Config
from .serverless_poc import PoCError, Snapshot, UnknownExecution
from .serverless_profile import (
    INSTALL_COMMAND,
    CLILaunch,
    binding_path,
    cli_config_path,
    load_binding,
)
from .sync import FileSync

logger = logging.getLogger(__name__)

BACKEND_ENV = "JUPYTER_DATABRICKS_KERNEL_BACKEND"
SERVERLESS_SSH = "serverless-ssh"
START_TIMEOUT = 360
SYNC_TIMEOUT = 60
CELL_TIMEOUT = 300
CLOSE_TIMEOUT = 2


def _connection_name(kernel_session_id: str) -> str:
    # The driver can derive this name from the kernel_info_reply session header.
    digest = hashlib.sha256(kernel_session_id.encode()).digest()[:11]
    return "jdk-" + base64.b32encode(digest).decode("ascii").rstrip("=").lower()


@dataclass(eq=False)
class _Admission:
    on_progress: Callable[[str], None] | None = None
    include_table: bool = False
    interrupted: bool = False
    finished: bool = False
    started: bool = False
    remote_started: bool = False
    owner_future: Future[dict[str, Any]] | None = None
    exchange: asyncio.Task[dict[str, Any]] | None = None


class ServerlessSSHExecutor:
    """Own one CLI process. A transport loss never reopens or replays the session."""

    def __init__(
        self, config: Config, session_id: str, *, kernel_session_id: str | None = None
    ) -> None:
        self._selector = FileSync(config, session_id)
        self._connection_name = _connection_name(kernel_session_id or uuid.uuid4().hex)
        self._marker = ("JDK-SSH-1:" + uuid.uuid4().hex + ":").encode()
        self._process: asyncio.subprocess.Process | None = None
        self._transport: asyncio.SubprocessTransport | None = None
        self._launch: CLILaunch | None = None
        self._ssh_spawn: asyncio.Task[None] | None = None
        self._ssh_spawn_admitted = False
        self._deferred_cleanup: asyncio.Task[None] | None = None
        self._preflight: asyncio.Task[tuple[str, str]] | None = None
        self._identity_process: subprocess.Popen[bytes] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._lifecycle = threading.Lock()
        self._serial = asyncio.Lock()
        self._close_lock = asyncio.Lock()
        self._shutdown: Future[None] | None = None
        self._calls: set[asyncio.Task[Any]] = set()
        self._closing = False
        self._admissions: dict[_Admission, None] = {}
        self._cleanup: asyncio.Task[None] | None = None
        self._closed = False
        self._unknown = False
        self._request_id = 0
        self._verified_snapshot: str | None = None

    def _command(self, launch: CLILaunch, principal: str) -> list[str]:
        worker = Path(__file__).with_name("_serverless_worker.py").read_text()
        args = shlex.join(
            ["-B", "-u", "-c", worker, self._marker.decode(), launch.host, principal]
        )
        remote_command = (
            'case "${DATABRICKS_VIRTUAL_ENV:-}" in\n'
            '  /*) if [ -f "$DATABRICKS_VIRTUAL_ENV" ]'
            ' && [ -x "$DATABRICKS_VIRTUAL_ENV" ]; then\n'
            '    exec "$DATABRICKS_VIRTUAL_ENV" ' + args + "\n"
            "  fi ;;\n"
            "esac\nexit 1"
        )
        return [
            launch.executable,
            "ssh",
            "connect",
            "--profile",
            launch.profile,
            "--name",
            self._connection_name,
            "--server-timeout",
            "1h",
            "--shutdown-delay",
            "30s",
            "--",
            remote_command,
        ]

    async def _receive(self, request_id: int) -> dict[str, Any]:
        process = self._process
        if process is None or process.stdout is None:
            raise EOFError("Serverless SSH output unavailable")
        while line := await process.stdout.readline():
            if line.startswith(self._marker):
                frame = json.loads(line[len(self._marker) :])
                if (
                    not isinstance(frame, dict)
                    or type(frame.get("id")) is not int
                    or frame["id"] != request_id
                ):
                    raise ValueError("SSH response does not match request")
                return frame
        raise EOFError("Serverless SSH connection closed")

    def _writer(self) -> asyncio.StreamWriter:
        process = self._process
        if self._closed or process is None or process.returncode is not None:
            raise EOFError("Serverless SSH connection closed")
        if process.stdin is None or process.stdin.is_closing():
            raise EOFError("Serverless SSH input closed")
        return process.stdin

    def _check_launch_allowed(self, admission: _Admission) -> None:
        # Called with the lifecycle lock held by each local admission boundary.
        if self._closing or self._closed or admission.interrupted:
            raise PoCError("Serverless SSH cell interrupted before dispatch")

    @staticmethod
    def _signal_identity(process: subprocess.Popen[bytes], sig: signal.Signals) -> None:
        if process.poll() is None:
            try:
                os.killpg(process.pid, sig)
            except ProcessLookupError:
                pass

    def _read_identity(
        self, admission: _Admission, launch: CLILaunch, *command: str
    ) -> dict[str, Any]:
        # Register the owned child under the same lock as stop and command admission.
        with self._lifecycle:
            self._check_launch_allowed(admission)
            process = subprocess.Popen(  # noqa: S603 - fixed args and pinned CLI
                launch.command(*command),
                cwd=launch.cwd,
                env=launch.env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            self._identity_process = process
        try:
            try:
                output, _ = process.communicate(timeout=15)
            except subprocess.TimeoutExpired:
                self._signal_identity(process, signal.SIGKILL)
                process.communicate(timeout=CLOSE_TIMEOUT)
                raise
            if process.returncode != 0:
                raise ValueError("Identity command failed")
            payload = json.loads(output)
            if not isinstance(payload, dict):
                raise ValueError("Expected CLI JSON object")
            return payload
        finally:
            with self._lifecycle:
                if process.poll() is not None:
                    self._identity_process = None

    async def _stop_preflight(self) -> bool:
        task = self._preflight
        if task is None:
            return True
        for sig in (signal.SIGTERM, signal.SIGKILL):
            with self._lifecycle:
                process = self._identity_process
                if process is not None:
                    self._signal_identity(process, sig)
            if not task.done():
                await asyncio.wait((task,), timeout=CLOSE_TIMEOUT)
            with self._lifecycle:
                if task.done() and self._identity_process is None:
                    task.exception()
                    return True
        # Keep the projection if the worker could still be using it.
        if task.done():
            task.exception()
        return False

    async def _start(self, admission: _Admission) -> None:
        logger.debug("Serverless SSH startup started")
        binding = load_binding()
        launch = CLILaunch(binding.profile, expected_host=binding.host)
        self._launch = launch
        async with asyncio.timeout(START_TIMEOUT):
            self._preflight = asyncio.create_task(
                asyncio.to_thread(
                    launch.identity,
                    read=partial(self._read_identity, admission, launch),
                )
            )
            principal, _ = await asyncio.shield(self._preflight)
            if principal != binding.principal:
                raise PoCError(
                    f"CLI workspace principal changed. Run {INSTALL_COMMAND}"
                )
            command = self._command(launch, principal)
            self._ssh_spawn = asyncio.create_task(
                self._spawn_ssh(admission, launch, command)
            )
            await asyncio.shield(self._ssh_spawn)
            if self._closed:
                raise EOFError("Serverless SSH startup interrupted")
            logger.debug("Serverless SSH subprocess started")
            response = await self._receive(0)
            if response.get("kind") != "ready":
                raise PoCError(
                    "Serverless SSH worker failed its interpreter or Spark setup"
                )
            logger.debug("Serverless SSH worker ready")

    async def _spawn_ssh(
        self, admission: _Admission, launch: CLILaunch, command: list[str]
    ) -> None:
        loop = asyncio.get_running_loop()

        def ssh_protocol() -> asyncio.subprocess.SubprocessStreamProtocol:
            # asyncio creates the protocol synchronously at the process launch
            # boundary. A recorded stop wins even before its owner-loop wakeup.
            with self._lifecycle:
                self._check_launch_allowed(admission)
                self._ssh_spawn_admitted = True
                return asyncio.subprocess.SubprocessStreamProtocol(
                    limit=FRAME_LIMIT, loop=loop
                )

        try:
            transport, protocol = await loop.subprocess_exec(
                ssh_protocol,
                *command,
                env=launch.env,
                cwd=launch.cwd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
        except FileNotFoundError:
            # Executable lookup failed after protocol admission, with no child to own.
            with self._lifecycle:
                self._ssh_spawn_admitted = False
            raise
        self._transport = transport
        self._process = asyncio.subprocess.Process(transport, protocol, loop)

    async def _request(
        self, admission: _Admission, kind: str, timeout: float, **payload: Any
    ) -> dict[str, Any]:
        self._request_id += 1
        request_id = self._request_id
        frame = json.dumps({"kind": kind, "id": request_id, **payload}).encode() + b"\n"
        async with asyncio.timeout(timeout):
            with self._lifecycle:
                if self._closing or admission.interrupted:
                    raise PoCError("Serverless SSH cell stopped before dispatch")
                writer = self._writer()
                if kind == "execute":
                    # A partial write can still dispatch a cell.
                    self._unknown = True
                writer.write(frame)
            await writer.drain()
            response = await self._receive(request_id)
            if kind == "execute":
                with self._lifecycle:
                    if response.get("kind") != "not_dispatched":
                        if payload.get("include_table") is not True:
                            response.pop("table", None)
                        if payload.get(
                            "include_table"
                        ) is not True or not is_png_preview(response.get("image_png")):
                            response.pop("image_png", None)
                        _validate_result(response)
                    self._unknown = False
                    admission.finished = True
            return response

    async def execute(
        self,
        code: str,
        *,
        on_progress: Callable[[str], None] | None = None,
        include_table: bool = False,
    ) -> dict[str, Any]:
        """Submit one complete cell transaction from any Jupyter shell loop."""
        if on_progress is None:
            admission = _Admission(include_table=include_table)
        else:
            caller_loop = asyncio.get_running_loop()
            caller_context = copy_context()
            callback = on_progress

            def notify(message: str) -> None:
                try:
                    caller_loop.call_soon_threadsafe(
                        callback, message, context=caller_context
                    )
                except RuntimeError:
                    # The requesting loop can close before the transport finishes.
                    pass

            admission = _Admission(on_progress=notify, include_table=include_table)
        with self._lifecycle:
            if self._closing:
                raise PoCError("Serverless SSH session is closed; restart the kernel")
            if self._loop is None:
                loop = asyncio.new_event_loop()
                self._loop = loop
                self._thread = threading.Thread(
                    target=self._run_loop,
                    args=(loop,),
                    daemon=True,
                )
                self._thread.start()
            self._admissions[admission] = None
            future = asyncio.run_coroutine_threadsafe(
                self._execute(admission, code), self._loop
            )
            admission.owner_future = future
        try:
            return await asyncio.wrap_future(future)
        except asyncio.CancelledError:
            with self._lifecycle:
                if admission.interrupted and not admission.started:
                    raise PoCError(
                        "Serverless SSH cell interrupted before dispatch"
                    ) from None
            raise
        finally:
            with self._lifecycle:
                self._admissions.pop(admission, None)

    @staticmethod
    def _run_loop(loop: asyncio.AbstractEventLoop) -> None:
        asyncio.set_event_loop(loop)
        try:
            loop.run_forever()
        finally:
            loop.close()

    async def _execute(self, admission: _Admission, code: str) -> dict[str, Any]:
        task = asyncio.current_task()
        if task is not None:
            self._calls.add(task)
        try:
            return await self._execute_serial(admission, code)
        finally:
            if task is not None:
                self._calls.discard(task)
            with self._lifecycle:
                admission.finished = True

    async def _execute_serial(self, admission: _Admission, code: str) -> dict[str, Any]:
        async with self._serial:
            with self._lifecycle:
                if admission.interrupted:
                    raise PoCError("Serverless SSH cell interrupted before dispatch")
                admission.started = True
            if self._unknown:
                raise UnknownExecution(
                    "Previous cell outcome is UNKNOWN; restart the kernel"
                )
            if self._closed:
                raise PoCError("Serverless SSH session is closed; restart the kernel")
            exchange = asyncio.create_task(self._exchange(admission, code))
            admission.exchange = exchange
            try:
                return await exchange
            except (Exception, asyncio.CancelledError) as error:
                with self._lifecycle:
                    interrupted = admission.interrupted
                    admission.finished = True
                if admission.remote_started:
                    cleanup = self._begin_cleanup()
                    if not interrupted:
                        await asyncio.shield(cleanup)
                if isinstance(error, asyncio.CancelledError) and not interrupted:
                    raise
                if self._unknown:
                    raise UnknownExecution(
                        "Cell outcome is UNKNOWN after dispatch; restart the kernel"
                    ) from None
                if interrupted:
                    raise PoCError(
                        "Serverless SSH cell interrupted before dispatch"
                    ) from None
                if isinstance(error, PoCError):
                    raise
                raise PoCError("Serverless SSH failed before cell dispatch") from None

    async def _exchange(self, admission: _Admission, code: str) -> dict[str, Any]:
        private_paths = (binding_path().parent, cli_config_path())
        logger.debug("Serverless SSH local snapshot capture started")
        snapshot = await asyncio.to_thread(
            Snapshot.capture, self._selector, excluded_paths=private_paths
        )
        logger.debug("Serverless SSH local snapshot capture completed")
        with self._lifecycle:
            if admission.interrupted:
                raise PoCError("Serverless SSH cell interrupted before dispatch")
            admission.remote_started = True
        if self._process is None:
            if self._closed:
                raise EOFError("Serverless SSH startup interrupted")
            if admission.on_progress is not None:
                admission.on_progress("Connecting to Serverless")
            await self._start(admission)
        if admission.on_progress is not None:
            admission.on_progress("Synchronizing files")
        logger.debug("Serverless SSH file synchronization started")
        await self._synchronize(admission, snapshot)
        logger.debug("Serverless SSH file synchronization completed")

        if admission.on_progress is not None:
            admission.on_progress("Executing cell")
        logger.debug("Serverless SSH cell request started")
        result = await self._request(
            admission,
            "execute",
            CELL_TIMEOUT,
            code=code,
            include_table=admission.include_table,
        )
        logger.debug("Serverless SSH cell reply received")
        if result.get("kind") == "not_dispatched":
            raise PoCError(
                "Serverless SSH could not restore the project before cell dispatch"
            )
        return result

    async def _synchronize(self, admission: _Admission, snapshot: Snapshot) -> None:
        digest = snapshot.snapshot_id
        async with asyncio.timeout(SYNC_TIMEOUT):
            ack: dict[str, Any] = {"kind": "sync_needed"}
            if self._verified_snapshot == digest:
                ack = await self._request(
                    admission, "sync", SYNC_TIMEOUT, digest=digest
                )
            if ack.get("kind") == "sync_needed":
                archive = {
                    name: base64.b64encode(data).decode()
                    for name, data in snapshot.files.items()
                }
                ack = await self._request(
                    admission, "sync", SYNC_TIMEOUT, files=archive, digest=digest
                )
        if ack.get("kind") != "synced" or ack.get("digest") != digest:
            raise PoCError("Serverless SSH sync readback failed before cell dispatch")
        self._verified_snapshot = digest

    def _signal(self, sig: signal.Signals) -> None:
        process = self._process
        if process is not None and process.returncode is None:
            try:
                os.killpg(process.pid, sig)
            except ProcessLookupError:
                pass

    def interrupt(self) -> None:
        """Mark the first admitted cell and wake its exchange on the owner loop."""
        with self._lifecycle:
            if self._loop is None or self._closing:
                return
            for admission in self._admissions:
                if not admission.finished:
                    self._stop_admission(self._loop, admission)
                    break

    def _stop_admission(
        self, loop: asyncio.AbstractEventLoop, admission: _Admission
    ) -> None:
        if admission.finished or admission.interrupted:
            return
        admission.interrupted = True
        if not admission.started and admission.owner_future is not None:
            admission.owner_future.cancel()
        else:
            loop.call_soon_threadsafe(self._cancel_exchange, admission)

    @staticmethod
    def _cancel_exchange(admission: _Admission) -> None:
        if not admission.finished and admission.exchange is not None:
            admission.exchange.cancel()

    def _begin_cleanup(self) -> asyncio.Task[None]:
        with self._lifecycle:
            self._closed = True
        if self._cleanup is None:
            self._signal(signal.SIGTERM)
            self._cleanup = asyncio.create_task(self._close())
        return self._cleanup

    async def _close(self) -> None:
        self._closed = True
        async with self._close_lock:
            preflight_stopped = await self._stop_preflight()
            spawn = self._ssh_spawn
            if spawn is not None and not spawn.done():
                await asyncio.wait((spawn,), timeout=CLOSE_TIMEOUT)
                if not spawn.done():
                    self._retain_ssh_cleanup(preflight_stopped, after_spawn=True)
                    return
            if spawn is not None and not spawn.cancelled():
                spawn.exception()
            process = self._process
            if process is not None:
                await self._stop_ssh(process)
                if process.returncode is None:
                    self._retain_ssh_cleanup(preflight_stopped, after_spawn=False)
                    return
            self._release_projection(preflight_stopped)

    async def _stop_ssh(self, process: asyncio.subprocess.Process) -> None:
        if process.stdin is not None:
            process.stdin.close()
        try:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    await asyncio.wait_for(process.wait(), CLOSE_TIMEOUT)
                    return
                except TimeoutError:
                    self._signal(sig)
            try:
                await asyncio.wait_for(process.wait(), CLOSE_TIMEOUT)
            except TimeoutError:
                pass
        finally:
            # Descendants can keep the peer descriptors open past process exit.
            if self._transport is not None:
                self._transport.close()

    def _release_projection(self, preflight_stopped: bool) -> None:
        if not preflight_stopped or self._launch is None:
            return
        if self._ssh_spawn_admitted and (
            self._process is None or self._process.returncode is None
        ):
            return
        self._launch.close()
        self._launch = None

    def _retain_ssh_cleanup(
        self, preflight_stopped: bool, *, after_spawn: bool
    ) -> None:
        # The caller's close remains bounded. The owner loop keeps the task and
        # the private projection until a late handle or exit can be observed.
        self._deferred_cleanup = asyncio.create_task(
            self._finish_deferred_ssh_cleanup(
                preflight_stopped, after_spawn=after_spawn
            )
        )
        self._deferred_cleanup.add_done_callback(self._stop_loop_if_idle)

    async def _finish_deferred_ssh_cleanup(
        self, preflight_stopped: bool, *, after_spawn: bool
    ) -> None:
        spawn = self._ssh_spawn
        if after_spawn and spawn is not None:
            await asyncio.gather(spawn, return_exceptions=True)
        process = self._process
        if process is not None and process.returncode is None:
            if after_spawn:
                self._signal(signal.SIGTERM)
                await self._stop_ssh(process)
            if process.returncode is None:
                await process.wait()
        self._release_projection(preflight_stopped)

    def _stop_loop_if_idle(self, completed: asyncio.Task[None] | None = None) -> None:
        if completed is not None and not completed.cancelled():
            completed.exception()
        if (
            self._shutdown is not None
            and self._shutdown.done()
            and (self._deferred_cleanup is None or self._deferred_cleanup.done())
        ):
            asyncio.get_running_loop().stop()

    async def _finish_shutdown(self) -> None:
        await self._begin_cleanup()
        # Let the active caller classify its lost reply, followed by queued callers.
        # The transport deadlines bound network work; cancel any remaining local wait.
        try:
            async with asyncio.timeout(CLOSE_TIMEOUT):
                async with self._serial:
                    pass
        except TimeoutError:
            pending = tuple(self._calls)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

    async def close(self) -> None:
        """Close the worker and bound shutdown even if a caller is still in flight."""
        with self._lifecycle:
            self._closing = True
            loop, thread = self._loop, self._thread
            if loop is None:
                return
            if self._shutdown is None:
                for admission in self._admissions:
                    self._stop_admission(loop, admission)
                self._shutdown = asyncio.run_coroutine_threadsafe(
                    self._finish_shutdown(), loop
                )
                self._shutdown.add_done_callback(
                    lambda _: loop.call_soon_threadsafe(self._stop_loop_if_idle)
                )
            future = self._shutdown
        await asyncio.shield(asyncio.wrap_future(future))
        if thread is not None:
            await asyncio.to_thread(thread.join, CLOSE_TIMEOUT)


def _validate_result(frame: dict[str, Any]) -> None:
    if (
        frame.get("kind") != "result"
        or not isinstance(frame.get("stdout"), str)
        or not isinstance(frame.get("stderr"), str)
        or ("value" in frame and not isinstance(frame["value"], str))
    ):
        raise ValueError("Invalid SSH cell response")
    if "table" in frame and (
        "value" not in frame or not is_table_preview(frame["table"])
    ):
        frame.pop("table")
    if "error" in frame:
        error = frame["error"]
        if (
            "value" in frame
            or not isinstance(error, dict)
            or error.keys() != {"ename", "evalue", "traceback"}
            or not isinstance(error["ename"], str)
            or not isinstance(error["evalue"], str)
            or not isinstance(error["traceback"], list)
            or not all(isinstance(line, str) for line in error["traceback"])
        ):
            raise ValueError("Invalid SSH cell error")
