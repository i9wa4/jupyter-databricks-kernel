"""Databricks Session Kernel for Jupyter."""

from __future__ import annotations

import asyncio
import html
import logging
import os
import threading
import time
import uuid
from typing import Any

from ipykernel.kernelbase import Kernel
from traitlets import default

from . import _WORKFLOW_GUIDE_URL, __version__
from ._deprecation import warn_if_python_311
from .config import Config
from .executor import DatabricksExecutor
from .serverless_ssh import BACKEND_ENV, SERVERLESS_SSH, ServerlessSSHExecutor
from .sync import FileSync, SetupError

logger = logging.getLogger(__name__)

# Spinner characters for progress animation
SPINNER_CHARS = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


class DatabricksKernel(Kernel):
    """Jupyter kernel that executes code on a remote Databricks cluster."""

    implementation = "databricks-session-kernel"
    implementation_version = __version__
    language = "python"
    language_version = "3.11"
    language_info = {
        "name": "python",
        "mimetype": "text/x-python",
        "file_extension": ".py",
    }
    banner = "Databricks Session Kernel - Execute Python on Databricks clusters"

    @default("help_links")
    def _default_help_links(self) -> list[dict[str, str]]:
        return [{"text": "Choose a notebook workflow", "url": _WORKFLOW_GUIDE_URL}]

    def __init__(self, **kwargs: Any) -> None:
        """Initialize the Databricks kernel."""
        super().__init__(**kwargs)
        self._python_311_notice = warn_if_python_311(for_notebook=True)
        self._session_id = str(uuid.uuid4())[:8]
        backend = os.environ.get(BACKEND_ENV, "classic")
        if backend not in {"classic", SERVERLESS_SSH}:
            raise ValueError(f"Unsupported kernel backend in {BACKEND_ENV}")
        self._serverless: ServerlessSSHExecutor | None = None
        if backend == SERVERLESS_SSH:
            self._kernel_config = Config.load(load_classic=False)
            self._serverless = ServerlessSSHExecutor(
                self._kernel_config,
                self._session_id,
                kernel_session_id=self.session.session
                if self.session is not None
                else None,
            )
        else:
            self._kernel_config = Config.load()
        self.executor: DatabricksExecutor | None = None
        self.file_sync: FileSync | None = None
        self._initialized = False
        self._last_cluster_zip_path: str | None = None
        self._sync_recovery_pending = False
        self._spinner_index = 0
        self._progress_display_id: str | None = None
        self._driver_logs_url: str | None = None
        # Track sync info for display during cell execution
        self._sync_info: str | None = None
        logger.info("Kernel initialized: session_id=%s", self._session_id)

    def _initialize(self, *, silent: bool = False) -> bool:
        """Initialize the Databricks connection.

        Returns:
            True if initialization succeeded, False otherwise.
        """
        if self._initialized:
            return True

        logger.debug("Initializing Databricks connection")

        # Validate configuration
        errors = self._kernel_config.validate()
        if errors:
            logger.error("Configuration validation failed: %s", errors)
            self._finish_classic_progress(silent=silent)
            if not silent:
                for error in errors:
                    self.send_response(
                        self.iopub_socket,
                        "stream",
                        {"name": "stderr", "text": f"Configuration error: {error}\n"},
                    )
            return False

        # Initialize executor and file sync (reuse existing if available)
        if self.executor is None:
            self.executor = DatabricksExecutor(self._kernel_config)
            # Cache driver logs URL
            self._driver_logs_url = self.executor.get_driver_logs_url()
        if self.file_sync is None:
            self.file_sync = FileSync(self._kernel_config, self._session_id)
        self._initialized = True
        logger.info(
            "Databricks connection initialized: cluster_id=%s",
            self._kernel_config.cluster_id,
        )
        return True

    def _send_sync_progress(self, message: str) -> None:
        """Send sync progress update to the frontend with spinner animation.

        Uses display_data with display_id for in-place updates.

        Args:
            message: Progress message to display.
        """
        spinner = SPINNER_CHARS[self._spinner_index % len(SPINNER_CHARS)]
        self._spinner_index += 1

        self._send_classic_progress(f"{spinner} {message}")

    def _send_classic_progress(self, text: str) -> None:
        update = self._progress_display_id is not None
        if self._progress_display_id is None:
            self._progress_display_id = f"progress-{uuid.uuid4().hex}"
        try:
            self._publish_progress(text, self._progress_display_id, update=update)
        except Exception:
            logger.debug("Could not publish Classic progress", exc_info=True)

    def _publish_progress(self, text: str, display_id: str, *, update: bool) -> None:
        self.send_response(
            self.iopub_socket,
            "update_display_data" if update else "display_data",
            {
                "data": {"text/plain": text},
                "metadata": {},
                "transient": {"display_id": display_id},
            },
        )

    def _run_with_spinner(
        self,
        message: str,
        func: Any,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """Run a function while displaying a spinner animation.

        Args:
            message: Message to display with spinner.
            func: Function to execute.
            *args: Positional arguments for the function.
            **kwargs: Keyword arguments for the function.

        Returns:
            The return value of the function.
        """
        result: Any = None
        error: BaseException | None = None
        done = threading.Event()

        def worker() -> None:
            nonlocal result, error
            try:
                result = func(*args, **kwargs)
            except BaseException as e:
                error = e
            finally:
                done.set()

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()

        # Update spinner while waiting
        while not done.is_set():
            self._send_sync_progress(message)
            done.wait(timeout=0.1)

        thread.join()

        if error is not None:
            raise error
        return result

    def _sync_files(self, *, silent: bool = False) -> tuple[bool, float, int]:
        """Synchronize files if needed.

        Returns:
            Tuple of (success, sync_elapsed_seconds, file_count).
            If sync was skipped, returns (True, 0.0, 0).
        """
        if self.file_sync is None or self.executor is None:
            return not self._sync_recovery_pending, 0.0, 0
        executor = self.executor

        try:
            logger.debug("Starting file sync")
            sync_start = time.monotonic()

            # Total steps: 4 local + 4 remote = 8
            total_steps = 8

            # Define progress callback with step info
            def sync_progress(message: str) -> None:
                # Prepend step info based on message content
                if "Collecting" in message:
                    step_msg = f"[1/{total_steps}] {message}"
                elif "Hashing" in message:
                    step_msg = f"[2/{total_steps}] {message}"
                elif "Creating" in message:
                    step_msg = f"[3/{total_steps}] {message}"
                elif "Uploading" in message:
                    step_msg = f"[4/{total_steps}] {message}"
                else:
                    step_msg = message
                self._send_sync_progress(step_msg)

            def execute_setup(description: str, code: str) -> Any:
                if silent:
                    return executor.execute(code, allow_reconnect=False)
                step_num = 5 + len(executed_setup_steps)
                result = self._run_with_spinner(
                    f"[{step_num}/{total_steps}] {description}...",
                    executor.execute,
                    code,
                    allow_reconnect=False,
                )
                executed_setup_steps.append(description)
                return result

            executed_setup_steps: list[str] = []
            stats = self.file_sync.sync_and_setup(
                executor,
                on_progress=None if silent else sync_progress,
                execute_setup=execute_setup,
            )
            self._sync_recovery_pending = False
            if stats is None:
                logger.debug("File sync skipped: no changes detected")
                return True, 0.0, 0
            self._last_cluster_zip_path = stats.cluster_zip_path

            sync_elapsed = time.monotonic() - sync_start
            logger.debug("File sync completed: %d files", stats.total_files)

            # Store sync info for display during cell execution
            sync_time_str = self._format_time(sync_elapsed)
            self._sync_info = f"Synced {stats.total_files} files in {sync_time_str}"

            return True, sync_elapsed, stats.total_files

        except SetupError as e:
            self._sync_recovery_pending = True
            self._finish_classic_progress(silent=silent)
            if not silent:
                self.send_response(
                    self.iopub_socket,
                    "stream",
                    {
                        "name": "stderr",
                        "text": f"Setup failed at '{e.description}': {e.error}\n",
                    },
                )
            return False, 0.0, 0
        except Exception as e:
            self._sync_recovery_pending = True
            logger.warning("File sync failed: %s", e)
            self._finish_classic_progress(silent=silent)
            if not silent:
                self.send_response(
                    self.iopub_socket,
                    "stream",
                    {"name": "stderr", "text": f"✗ Sync failed: {e}\n"},
                )
            return False, 0.0, 0
        finally:
            if self._sync_recovery_pending:
                # Upload can succeed before setup fails. Keep the next sync required.
                self.file_sync.invalidate_context_setup()

    def _handle_reconnection(
        self, *, defer_setup: bool = False, silent: bool = False
    ) -> None:
        """Notify about state loss and restore setup when the outcome is known."""
        logger.info("Session reconnected")
        self._sync_info = None
        if not silent:
            self.send_response(
                self.iopub_socket,
                "stream",
                {
                    "name": "stderr",
                    "text": "Session reconnected. Variables have been reset.\n",
                },
            )

        if defer_setup:
            self._last_cluster_zip_path = None
            if self.file_sync is not None:
                self.file_sync.invalidate_context_setup()
                self._sync_recovery_pending = True
            return

        # Re-run setup code if we have synced files before
        if self.file_sync and self._last_cluster_zip_path and self.executor:
            try:
                setup_code = self.file_sync.get_setup_code(self._last_cluster_zip_path)
                result = self.executor.execute(setup_code, allow_reconnect=False)
                if result.status != "ok":
                    err = result.error
                    logger.warning("Failed to restore sys.path: %s", err)
                    if not silent:
                        self.send_response(
                            self.iopub_socket,
                            "stream",
                            {
                                "name": "stderr",
                                "text": f"Warning: Failed to restore sys.path: {err}\n",
                            },
                        )
            except Exception as e:
                # Notify user but don't fail the main execution
                logger.warning("Failed to restore sys.path: %s", e)
                if not silent:
                    self.send_response(
                        self.iopub_socket,
                        "stream",
                        {
                            "name": "stderr",
                            "text": f"Warning: Failed to restore sys.path: {e}\n",
                        },
                    )

    def _send_progress(
        self,
        cluster_state: str,
        command_status: str,
        elapsed_seconds: float,
    ) -> None:
        """Send progress update to the frontend.

        Uses display_data with transient flag so output is not persisted.

        Args:
            cluster_state: Current cluster state (e.g., "RUNNING").
            command_status: Current command status (e.g., "RUNNING").
            elapsed_seconds: Elapsed time in seconds.
        """
        # Get spinner character
        spinner = SPINNER_CHARS[self._spinner_index % len(SPINNER_CHARS)]
        self._spinner_index += 1

        # Format elapsed time with 1 decimal for smooth animation feedback
        elapsed_str = f"{elapsed_seconds:.1f}s"

        # Build progress message lines
        lines = []

        # Add sync info if available (first line)
        if self._sync_info:
            lines.append(f"✓ {self._sync_info}")

        # Add execution progress (with spinner)
        lines.append(
            f"{spinner} Cluster: {cluster_state} | "
            f"Command: {command_status} | {elapsed_str}"
        )

        # Add driver logs URL
        if self._driver_logs_url:
            lines.append(f"  Driver logs: {self._driver_logs_url}")

        self._send_classic_progress("\n".join(lines))

    def _format_time(self, seconds: float) -> str:
        """Format time in seconds to human-readable string.

        Args:
            seconds: Time in seconds.

        Returns:
            Formatted time string (e.g., "1.2s" or "45s").
        """
        if seconds < 10:
            return f"{seconds:.1f}s"
        return f"{seconds:.0f}s"

    def _show_python_311_notice(self) -> None:
        notice = self._python_311_notice
        if notice is None:
            return
        self._python_311_notice = None
        self.send_response(
            self.iopub_socket,
            "stream",
            {
                "name": "stderr",
                "text": f"FutureWarning: {notice}\n",
            },
        )

    async def do_execute(
        self,
        code: Any,
        silent: Any,
        store_history: Any = True,
        user_expressions: Any = None,
        allow_stdin: Any = False,
        *,
        cell_meta: Any = None,
        cell_id: Any = None,
    ) -> dict[str, Any]:
        """Execute code on the Databricks cluster.

        Args:
            code: The code to execute.
            silent: Whether to suppress output.
            store_history: Whether to store the code in history.
            user_expressions: User expressions to evaluate.
            allow_stdin: Whether to allow stdin.
            cell_id: The cell ID.

        Returns:
            Execution result dictionary.
        """
        # Skip empty code
        code_str = str(code).strip()
        if not code_str:
            return {
                "status": "ok",
                "execution_count": self.execution_count,
                "payload": [],
                "user_expressions": {},
            }

        if self._serverless is not None:
            return await self._execute_serverless(str(code), silent)

        try:
            return self._execute_classic(code_str, silent=bool(silent))
        finally:
            self._finish_classic_progress(silent=silent)
            self._spinner_index = 0
            self._sync_info = None

    def _finish_classic_progress(self, *, silent: bool) -> None:
        if self._progress_display_id is not None:
            self._progress_display_id = None
            try:
                # The Classic path calls this before publishing persistent output.
                self.send_response(self.iopub_socket, "clear_output", {"wait": False})
            except Exception:
                logger.debug("Could not clear Classic progress", exc_info=True)
        if not silent:
            try:
                self._show_python_311_notice()
            except Exception:
                logger.debug("Could not publish the Python 3.11 notice", exc_info=True)

    def _execute_classic(self, code: str, *, silent: bool) -> dict[str, Any]:
        started = time.monotonic()
        if not self._initialized and not silent:
            self._send_sync_progress("Initializing connection | 0.0s")
        if not self._initialize(silent=silent):
            return {
                "status": "error",
                "execution_count": self.execution_count,
                "ename": "ConfigurationError",
                "evalue": "Failed to initialize Databricks connection",
                "traceback": [],
            }

        if not silent:
            self._send_sync_progress(f"Sync/setup | {time.monotonic() - started:.1f}s")
        sync_success, _, _ = self._sync_files(silent=silent)
        if not sync_success:
            return {
                "status": "error",
                "execution_count": self.execution_count,
                "ename": "SyncError",
                "evalue": "File sync failed",
                "traceback": [],
            }

        # Execute on Databricks with progress tracking
        assert self.executor is not None
        exec_start_time = time.monotonic()
        try:
            if not silent:
                self._send_sync_progress(
                    f"Dispatching command | {exec_start_time - started:.1f}s"
                )
            result = self.executor.execute(
                code,
                on_progress=self._send_progress if not silent else None,
            )
            self._finish_classic_progress(silent=silent)

            if result.reconnected:
                self._handle_reconnection(
                    defer_setup=result.outcome_unknown or result.submission_rejected,
                    silent=silent,
                )

            logger.debug("Execution completed: status=%s", result.status)

            if result.status == "ok":
                if not silent:
                    # Display text output
                    if result.output:
                        self.send_response(
                            self.iopub_socket,
                            "stream",
                            {"name": "stdout", "text": result.output},
                        )

                    # Display images
                    if result.images:
                        for image_data in result.images:
                            mime_type, base64_data = self._parse_data_url(image_data)
                            if mime_type and base64_data:
                                self.send_response(
                                    self.iopub_socket,
                                    "display_data",
                                    {
                                        "data": {mime_type: base64_data},
                                        "metadata": {},
                                    },
                                )

                    # Display table
                    if result.table_data is not None:
                        html_table = self._generate_html_table(
                            result.table_data, result.table_schema
                        )
                        self.send_response(
                            self.iopub_socket,
                            "display_data",
                            {
                                "data": {"text/html": html_table},
                                "metadata": {},
                            },
                        )

                return {
                    "status": "ok",
                    "execution_count": self.execution_count,
                    "payload": [],
                    "user_expressions": {},
                }
            else:
                # Handle error
                error_msg = result.error or "Unknown error"
                traceback = result.traceback or []
                ename = (
                    "UnknownExecution" if result.outcome_unknown else "ExecutionError"
                )

                if not silent:
                    self.send_response(
                        self.iopub_socket,
                        "error",
                        {
                            "ename": ename,
                            "evalue": error_msg,
                            "traceback": traceback,
                        },
                    )
                return {
                    "status": "error",
                    "execution_count": self.execution_count,
                    "ename": ename,
                    "evalue": error_msg,
                    "traceback": traceback,
                }

        except Exception as e:
            self._finish_classic_progress(silent=silent)
            logger.error("Execution error: %s", e)
            error_msg = str(e)
            if not silent:
                self.send_response(
                    self.iopub_socket,
                    "error",
                    {
                        "ename": type(e).__name__,
                        "evalue": error_msg,
                        "traceback": [error_msg],
                    },
                )
            return {
                "status": "error",
                "execution_count": self.execution_count,
                "ename": type(e).__name__,
                "evalue": error_msg,
                "traceback": [error_msg],
            }

    async def _execute_serverless(self, code: str, silent: bool) -> dict[str, Any]:
        assert self._serverless is not None
        loop = asyncio.get_running_loop()
        started = loop.time()
        display_id = f"progress-{uuid.uuid4().hex}"
        timer: asyncio.TimerHandle | None = None
        stage = ""
        updates = 0
        finished = False
        preserve_sync_error = False

        def tick() -> None:
            nonlocal timer, updates
            if finished:
                return
            spinner = SPINNER_CHARS[updates % len(SPINNER_CHARS)]
            self._publish_progress(
                f"{spinner} {stage} | {loop.time() - started:.1f}s",
                display_id,
                update=updates > 0,
            )
            updates += 1
            timer = loop.call_later(0.5, tick)

        def show_progress(message: str) -> None:
            nonlocal stage
            if finished:
                return
            if timer is not None:
                timer.cancel()
            stage = message
            tick()

        try:
            result = await self._serverless.execute(
                code,
                on_progress=None if silent else show_progress,
                include_table=not silent,
            )
        except Exception as error:
            message = str(error)
            traceback_lines = []
            preserve_sync_error = (
                message == "Serverless SSH sync readback failed before cell dispatch"
            )
            if preserve_sync_error:
                # nbclient renders traceback lines for failed notebook execution.
                traceback_lines = [message]
            result = {
                "error": {
                    "ename": type(error).__name__,
                    "evalue": message,
                    "traceback": traceback_lines,
                }
            }
        finally:
            finished = True
            if timer is not None:
                timer.cancel()
            if updates:
                # Only the progress display has been sent so far for this cell.
                try:
                    self.send_response(
                        self.iopub_socket, "clear_output", {"wait": False}
                    )
                except Exception:
                    if not preserve_sync_error:
                        raise
                    logger.debug("Could not clear Serverless SSH sync progress")
        if not silent:
            self._show_python_311_notice()
            for name in ("stdout", "stderr"):
                if result.get(name):
                    self.send_response(
                        self.iopub_socket,
                        "stream",
                        {"name": name, "text": result[name]},
                    )
        if "error" in result:
            if not silent:
                self.send_response(self.iopub_socket, "error", result["error"])
            return {
                "status": "error",
                "execution_count": self.execution_count,
                **result["error"],
            }
        if not silent and "value" in result:
            data = {"text/plain": result["value"]}
            if (image := result.get("image_png")) is not None:
                data["image/png"] = image
            if (table := result.get("table")) is not None:
                if (rendered := self._render_table_preview(table)) is not None:
                    data["text/html"] = rendered
            self.send_response(
                self.iopub_socket,
                "execute_result",
                {
                    "execution_count": self.execution_count,
                    "data": data,
                    "metadata": {},
                },
            )
        return {
            "status": "ok",
            "execution_count": self.execution_count,
            "payload": [],
            "user_expressions": {},
        }

    def _render_table_preview(self, table: dict[str, Any]) -> str | None:
        columns, rows = table["columns"], table["rows"]
        schema = [{"name": label} for label in columns]
        limit = 256 * 1024

        def render(count: int) -> str:
            markup = self._generate_html_table(rows[:count], schema)
            if table["truncated"] or count < len(rows):
                markup += (
                    f"<p>Table preview truncated ({count} of "
                    f"{table['total_rows']} rows, "
                    f"{len(columns)} of {table['total_columns']} columns).</p>"
                )
            return markup

        try:
            full = render(len(rows))
            if len(full.encode("utf-8")) <= limit:
                return full
            # The escape expansion depends on the actual cells. Keep the largest
            # leading subset, including its final truncation annotation.
            low, high = 1, len(rows) - 1
            best = None
            while low <= high:
                middle = (low + high) // 2
                candidate = render(middle)
                if len(candidate.encode("utf-8")) <= limit:
                    best = candidate
                    low = middle + 1
                else:
                    high = middle - 1
            return best
        except UnicodeEncodeError:
            return None

    async def interrupt_request(self, stream: Any, ident: Any, parent: Any) -> None:
        """Disconnect the Serverless worker for an in-flight interrupt."""
        if self._serverless is None:
            await super().interrupt_request(stream, ident, parent)
            return
        self._serverless.interrupt()
        if self.session is not None:
            self.session.send(
                stream, "interrupt_reply", {"status": "ok"}, parent, ident=ident
            )

    def _parse_data_url(self, data_url: str) -> tuple[str | None, str | None]:
        """Parse a Data URL into MIME type and base64 data.

        Args:
            data_url: Data URL string (e.g., "data:image/png;base64,iVBOR...").

        Returns:
            Tuple of (mime_type, base64_data) or (None, None) if invalid.
        """
        if not data_url.startswith("data:"):
            return None, None

        try:
            # data:image/png;base64,iVBOR...
            header, base64_data = data_url.split(",", 1)
            # data:image/png;base64
            mime_part = header[5:]  # Remove "data:"
            # image/png;base64 -> image/png
            mime_type = mime_part.split(";")[0]
            return mime_type, base64_data
        except (ValueError, IndexError):
            return None, None

    def _generate_html_table(
        self,
        data: list[list[Any]],
        schema: list[dict[str, Any]] | None,
    ) -> str:
        """Generate an HTML table from table data.

        Args:
            data: List of rows, where each row is a list of cell values.
            schema: Optional list of column definitions with "name" keys.

        Returns:
            HTML table string.
        """
        html_parts = ['<table border="1" class="dataframe">']

        # Header
        if schema:
            html_parts.append("<thead><tr>")
            for col in schema:
                name = col.get("name", "")
                html_parts.append(f"<th>{html.escape(str(name))}</th>")
            html_parts.append("</tr></thead>")

        # Body
        html_parts.append("<tbody>")
        for row in data:
            html_parts.append("<tr>")
            for cell in row:
                cell_str = "" if cell is None else str(cell)
                html_parts.append(f"<td>{html.escape(cell_str)}</td>")
            html_parts.append("</tr>")
        html_parts.append("</tbody>")

        html_parts.append("</table>")
        return "".join(html_parts)

    async def do_shutdown(self, restart: bool) -> dict[str, Any]:
        """Shutdown the kernel.

        Args:
            restart: Whether this is a restart.

        Returns:
            Shutdown result dictionary.
        """
        logger.info("Shutting down kernel: restart=%s", restart)
        if self._serverless is not None:
            await self._serverless.close()
            return {"status": "ok", "restart": restart}
        if restart:
            # On restart, keep the execution context alive for session continuity
            # Only reset the initialized flag so we can re-initialize on next execute
            self._initialized = False
            return {"status": "ok", "restart": restart}

        # Full shutdown: clean up everything
        # Clean up file sync
        if self.file_sync:
            try:
                self.file_sync.cleanup()
            except Exception as e:
                logger.debug("File sync cleanup error (ignored): %s", e)
            self.file_sync = None

        # Destroy execution context
        if self.executor:
            try:
                self.executor.destroy_context()
            except Exception as e:
                logger.debug("Executor cleanup error (ignored): %s", e)
            self.executor = None

        self._initialized = False
        self._last_cluster_zip_path = None
        self._sync_recovery_pending = False
        logger.debug("Kernel shutdown complete")
        return {"status": "ok", "restart": restart}
