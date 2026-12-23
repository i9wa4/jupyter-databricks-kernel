"""Databricks execution context management."""

from __future__ import annotations

import base64
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import timedelta
from functools import partial
from typing import TYPE_CHECKING, Any

from databricks.sdk import WorkspaceClient
from databricks.sdk.errors import (
    BadRequest,
    NotFound,
    PermissionDenied,
    Unauthenticated,
)
from databricks.sdk.service import compute
from databricks.sdk.service.compute import ResultType

from . import __version__

if TYPE_CHECKING:
    from databricks.sdk.service._internal import Wait

    from .config import Config

logger = logging.getLogger(__name__)

# Retry and timeout configuration
RECONNECT_DELAY_SECONDS = 1.0  # Delay before reconnection attempt
CONTEXT_CREATION_TIMEOUT = timedelta(minutes=5)  # Timeout for context creation
COMMAND_EXECUTION_TIMEOUT = timedelta(minutes=10)  # Timeout for command execution
API_POLL_INTERVAL_SECONDS = 1.0  # Interval between API status polls
DISPLAY_UPDATE_INTERVAL_SECONDS = 0.1  # Interval between display updates

# Progress callback type
# Args: cluster_state, command_status, elapsed_seconds
ProgressCallback = Callable[[str, str, float], None]

# A submit can be retried only when the provider explicitly rejects the context.
_CONTEXT_REFERENCE = r"(?:execution\s+)?context(?:[_ ]id)?"
CONTEXT_ERROR_PATTERN = re.compile(
    rf"(?:error:\s*)?(?:the\s+)?(?:{_CONTEXT_REFERENCE}\s+"
    r"(?:not\s+found|does\s+not\s+exist|(?:is\s+)?invalid|"
    r"is\s+not\s+valid|(?:(?:has|is)\s+)?expired)"
    rf"|invalid\s+{_CONTEXT_REFERENCE}(?:\s+provided)?"
    rf"|(?:expired|no\s+such)\s+{_CONTEXT_REFERENCE})\.?",
    re.IGNORECASE,
)


class _CommandRejected(RuntimeError):
    """The provider rejected submission before accepting a command."""


class _ContextRejected(_CommandRejected):
    """The provider explicitly rejected the command context."""


class _CommandOutcomeUnknown(RuntimeError):
    pass


@dataclass
class ExecutionResult:
    """Result of a command execution."""

    status: str
    output: str | None = None
    error: str | None = None
    traceback: list[str] | None = None
    reconnected: bool = False
    images: list[str] | None = None
    table_data: list[list[Any]] | None = None
    table_schema: list[dict[str, Any]] | None = None
    outcome_unknown: bool = False
    submission_rejected: bool = False


class DatabricksExecutor:
    """Manages Databricks execution context and command execution."""

    def __init__(
        self,
        config: Config,
        client: WorkspaceClient | None = None,
        caller: str = "jupyter-databricks-kernel",
    ) -> None:
        """Initialize the executor.

        Args:
            config: Kernel configuration.
            client: Optional WorkspaceClient instance for dependency injection.
                If not provided, a client will be created lazily when needed.
            caller: Identifier for the calling tool, used for execution
                attribution in Databricks audit logs via the User-Agent header.
                Defaults to "jupyter-databricks-kernel". MCP servers and CLI
                tools should pass their own identifier.
        """
        self.config = config
        self.client = client
        self.caller = caller
        self.context_id: str | None = None

    def _ensure_client(self) -> WorkspaceClient:
        """Ensure the WorkspaceClient is initialized.

        Returns:
            The WorkspaceClient instance.
        """
        if self.client is None:
            self.client = WorkspaceClient(
                product=self.caller,
                product_version=__version__,
            )
        return self.client

    def _ensure_cluster_running(self) -> None:
        """Ensure the cluster is running, starting it if necessary.

        If the cluster is in TERMINATED state, this method will start it
        and wait until it reaches RUNNING state.
        """
        if not self.config.cluster_id:
            return

        client = self._ensure_client()
        cluster = client.clusters.get(self.config.cluster_id)

        if cluster.state == compute.State.TERMINATED:
            logger.info("Cluster is terminated, starting...")
            client.clusters.start(self.config.cluster_id)
            client.clusters.wait_get_cluster_running(self.config.cluster_id)
            logger.info("Cluster is now running")

    def get_cluster_state(self) -> str:
        """Get the current cluster state.

        Returns:
            Cluster state string (e.g., "RUNNING", "PENDING", "TERMINATED").
        """
        if not self.config.cluster_id:
            return "UNKNOWN"

        try:
            client = self._ensure_client()
            cluster = client.clusters.get(self.config.cluster_id)
            return str(cluster.state.value).upper() if cluster.state else "UNKNOWN"
        except Exception as e:
            logger.debug("Failed to get cluster state: %s", e)
            return "UNKNOWN"

    def get_driver_logs_url(self) -> str | None:
        """Get the URL to the driver logs page for the cluster.

        Returns:
            URL string or None if not available.
        """
        if not self.config.cluster_id:
            return None

        try:
            client = self._ensure_client()
            host = client.config.host
            if host:
                # Remove trailing slash if present
                host = host.rstrip("/")
                return f"{host}/compute/clusters/{self.config.cluster_id}/driver-logs"
            return None
        except Exception as e:
            logger.debug("Failed to get driver logs URL: %s", e)
            return None

    def create_context(self) -> None:
        """Create an execution context on the Databricks cluster."""
        self._ensure_cluster_running()

        if self.context_id is not None:
            return  # Context already exists

        if not self.config.cluster_id:
            raise ValueError("Cluster ID is not configured")

        client = self._ensure_client()
        response = client.command_execution.create(
            cluster_id=self.config.cluster_id,
            language=compute.Language.PYTHON,
        ).result(timeout=CONTEXT_CREATION_TIMEOUT)

        if response and response.id:
            self.context_id = response.id

    def reconnect(self) -> None:
        """Recreate the execution context.

        Destroys the old context (if any) and creates a new one.
        Used when the existing context becomes invalid.
        """
        logger.info("Reconnecting: creating new execution context")
        # Try to destroy old context to avoid resource leak on cluster
        # Ignore errors since context may already be invalid
        try:
            self.destroy_context()
        except Exception as e:
            logger.debug("Failed to destroy old context: %s", e)
            self.context_id = None
        self.create_context()

    def _is_context_invalid_error(self, error: Exception) -> bool:
        """Return whether the provider explicitly rejected the command context."""
        return CONTEXT_ERROR_PATTERN.fullmatch(str(error).strip()) is not None

    def execute(
        self,
        code: str,
        *,
        allow_reconnect: bool = True,
        on_progress: ProgressCallback | None = None,
        timeout: timedelta | None = None,
    ) -> ExecutionResult:
        """Execute code on the Databricks cluster.

        Args:
            code: The Python code to execute.
            allow_reconnect: If True, attempt to reconnect on context errors.
            on_progress: Optional callback for progress updates.
                Called with (cluster_state, command_status, elapsed_seconds).
            timeout: Execution timeout (default: COMMAND_EXECUTION_TIMEOUT).

        Returns:
            Execution result containing output or error.
        """
        if self.context_id is None:
            self.create_context()

        if self.context_id is None:
            return ExecutionResult(
                status="error",
                error="Failed to create execution context",
            )

        if not self.config.cluster_id:
            return ExecutionResult(
                status="error",
                error="Cluster ID is not configured",
            )

        run = (
            partial(self._execute_with_polling, code, on_progress, timeout=timeout)
            if on_progress
            else partial(self._execute_internal, code, timeout=timeout)
        )
        recovering = False
        reconnected = False
        try:
            try:
                return run()
            except _ContextRejected:
                if not allow_reconnect:
                    raise
                recovering = True
                logger.info("Command rejected because the Classic context was invalid")
                time.sleep(RECONNECT_DELAY_SECONDS)
                self.reconnect()
                if self.context_id is None:
                    raise RuntimeError("Failed to create execution context") from None
                reconnected = True
                return replace(run(), reconnected=True)
        except _CommandOutcomeUnknown as error:
            message = "Command outcome is unknown. Check its effects before rerunning."
            if detail := str(error):
                message = f"{detail}. {message}"
            if reconnected:
                message += " The execution context was recreated."
            logger.warning("%s", message)
            return ExecutionResult(
                status="error",
                error=message,
                reconnected=reconnected,
                outcome_unknown=True,
            )
        except _CommandRejected as error:
            message = str(error)
            if reconnected:
                message += " The execution context was recreated."
            logger.warning("Command submission rejected: %s", message)
            return ExecutionResult(
                status="error",
                error=message,
                reconnected=reconnected,
                submission_rejected=True,
            )
        except Exception as error:
            if recovering:
                logger.error("Reconnection failed: %s", error)
                return ExecutionResult(
                    status="error", error=f"Reconnection failed: {error}"
                )
            logger.error("Execution failed: %s", error)
            return ExecutionResult(status="error", error=str(error))

    def _submit_command(
        self, client: WorkspaceClient, code: str
    ) -> Wait[compute.CommandStatusResponse]:
        try:
            waiter = client.command_execution.execute(
                cluster_id=self.config.cluster_id,
                context_id=self.context_id,
                language=compute.Language.PYTHON,
                command=code,
            )
        except (BadRequest, NotFound) as error:
            if self._is_context_invalid_error(error):
                raise _ContextRejected(str(error)) from error
            raise _CommandRejected(str(error)) from error
        except (PermissionDenied, Unauthenticated) as error:
            raise _CommandRejected(str(error)) from error
        except Exception as error:
            raise _CommandOutcomeUnknown from error
        if not waiter.command_id:
            raise _CommandOutcomeUnknown
        return waiter

    def _execute_internal(
        self, code: str, timeout: timedelta | None = None
    ) -> ExecutionResult:
        """Internal execution without reconnection logic.

        Args:
            code: The Python code to execute.
            timeout: Execution timeout (default: COMMAND_EXECUTION_TIMEOUT).

        Returns:
            Execution result containing output or error.

        Raises:
            Exception: If execution fails due to API errors.
        """
        client = self._ensure_client()
        waiter = self._submit_command(client, code)
        effective_timeout = timeout or COMMAND_EXECUTION_TIMEOUT
        try:
            response = waiter.result(timeout=effective_timeout)
        except TimeoutError as error:
            try:
                client.command_execution.cancel(
                    cluster_id=self.config.cluster_id,
                    context_id=self.context_id,
                    command_id=waiter.command_id,
                )
            except Exception:
                pass
            timeout_seconds = effective_timeout.total_seconds()
            raise _CommandOutcomeUnknown(
                f"Command execution timed out after {timeout_seconds}s"
            ) from error
        except Exception as error:
            raise _CommandOutcomeUnknown from error

        if response is None:
            raise _CommandOutcomeUnknown

        # Parse the response
        status = str(response.status) if response.status else "unknown"

        # Handle results
        if response.results:
            results = response.results

            # Check for error
            if results.cause:
                return ExecutionResult(
                    status="error",
                    error=results.cause,
                    traceback=results.summary.split("\n") if results.summary else None,
                )

            # Process results based on result_type
            output = None
            images = None
            table_data = None
            table_schema = None

            result_type = results.result_type

            if result_type == ResultType.IMAGE:
                # Single image
                if results.file_name:
                    processed = self._process_image(results.file_name)
                    if processed:
                        images = [processed]
            elif result_type == ResultType.IMAGES:
                # Multiple images
                if results.file_names:
                    images = []
                    for file_name in results.file_names:
                        processed = self._process_image(file_name)
                        if processed:
                            images.append(processed)
            elif result_type == ResultType.TABLE:
                # Table data
                table_data = results.data
                table_schema = results.schema
            else:
                # TEXT or other types
                if results.data is not None:
                    output = str(results.data)
                elif results.summary:
                    output = results.summary

            return ExecutionResult(
                status="ok",
                output=output,
                images=images if images else None,
                table_data=table_data,
                table_schema=table_schema,
            )

        return ExecutionResult(status=status)

    def _execute_with_polling(
        self,
        code: str,
        on_progress: ProgressCallback,
        timeout: timedelta | None = None,
    ) -> ExecutionResult:
        """Execute code with polling for progress updates.

        Args:
            code: The Python code to execute.
            on_progress: Callback for progress updates.
            timeout: Execution timeout (default: COMMAND_EXECUTION_TIMEOUT).

        Returns:
            Execution result containing output or error.

        Raises:
            Exception: If execution fails due to API errors.
            _CommandOutcomeUnknown: If an accepted command has no known outcome.
        """
        client = self._ensure_client()
        start_time = time.time()
        timeout_seconds = (timeout or COMMAND_EXECUTION_TIMEOUT).total_seconds()

        # Start execution without blocking
        waiter = self._submit_command(client, code)
        command_id = waiter.command_id

        # Poll for status with separate intervals for API and display updates
        last_api_poll = 0.0
        cluster_state = "UNKNOWN"
        command_status = "UNKNOWN"
        response = None

        while True:
            elapsed = time.time() - start_time

            # Check timeout
            if elapsed > timeout_seconds:
                # Try to cancel the command
                try:
                    client.command_execution.cancel(
                        cluster_id=self.config.cluster_id,
                        context_id=self.context_id,
                        command_id=command_id,
                    )
                except Exception:
                    pass
                raise _CommandOutcomeUnknown(
                    f"Command execution timed out after {timeout_seconds}s"
                )

            # Poll API at slower interval (1 second)
            if elapsed - last_api_poll >= API_POLL_INTERVAL_SECONDS or response is None:
                last_api_poll = elapsed
                cluster_state = self.get_cluster_state()
                # These are guaranteed non-None by execute() checks
                assert self.config.cluster_id is not None
                assert self.context_id is not None
                try:
                    response = client.command_execution.command_status(
                        cluster_id=self.config.cluster_id,
                        context_id=self.context_id,
                        command_id=command_id,
                    )
                except Exception as error:
                    raise _CommandOutcomeUnknown from error
                if response is None:
                    raise _CommandOutcomeUnknown
                command_status = (
                    str(response.status.value).upper() if response.status else "UNKNOWN"
                )

                # Check if finished
                if response.status in (
                    compute.CommandStatus.FINISHED,
                    compute.CommandStatus.ERROR,
                    compute.CommandStatus.CANCELLED,
                ):
                    # Final progress update before returning
                    on_progress(cluster_state, command_status, elapsed)
                    return self._parse_command_response(response)

            # Update display at faster interval (0.1 second)
            on_progress(cluster_state, command_status, elapsed)

            time.sleep(DISPLAY_UPDATE_INTERVAL_SECONDS)

    def _parse_command_response(
        self,
        response: compute.CommandStatusResponse,
    ) -> ExecutionResult:
        """Parse command status response into ExecutionResult.

        Args:
            response: The command status response.

        Returns:
            Parsed ExecutionResult.
        """
        if response is None:
            return ExecutionResult(
                status="error",
                error="No response from Databricks",
            )

        status = str(response.status) if response.status else "unknown"

        if response.results:
            results = response.results

            if results.cause:
                return ExecutionResult(
                    status="error",
                    error=results.cause,
                    traceback=results.summary.split("\n") if results.summary else None,
                )

            output = None
            images = None
            table_data = None
            table_schema = None

            result_type = results.result_type

            if result_type == ResultType.IMAGE:
                if results.file_name:
                    processed = self._process_image(results.file_name)
                    if processed:
                        images = [processed]
            elif result_type == ResultType.IMAGES:
                if results.file_names:
                    images = []
                    for file_name in results.file_names:
                        processed = self._process_image(file_name)
                        if processed:
                            images.append(processed)
            elif result_type == ResultType.TABLE:
                table_data = results.data
                table_schema = results.schema
            else:
                if results.data is not None:
                    output = str(results.data)
                elif results.summary:
                    output = results.summary

            return ExecutionResult(
                status="ok",
                output=output,
                images=images if images else None,
                table_data=table_data,
                table_schema=table_schema,
            )

        return ExecutionResult(status=status)

    def _process_image(self, file_ref: str) -> str | None:
        """Process an image reference to a Data URL.

        Args:
            file_ref: Either a Data URL or a FileStore path.

        Returns:
            Data URL string or None if processing fails.
        """
        if file_ref.startswith("data:"):
            # Already a Data URL
            return file_ref
        else:
            # FileStore path - download and convert to Data URL
            return self._download_filestore_image(file_ref)

    def _download_filestore_image(self, path: str) -> str | None:
        """Download an image from FileStore and convert to Data URL.

        Args:
            path: FileStore path (e.g., /plots/xxx.png).

        Returns:
            Data URL string or None if download fails.
        """
        try:
            client = self._ensure_client()
            # /plots/xxx.png -> /FileStore/plots/xxx.png
            full_path = f"/FileStore{path}"
            response = client.files.download(full_path)
            if response.contents is None:
                logger.warning("No content in FileStore download response")
                return None
            content = response.contents.read()
            base64_data = base64.b64encode(content).decode("utf-8")
            mime_type = self._get_mime_type(path)
            return f"data:{mime_type};base64,{base64_data}"
        except Exception as e:
            logger.warning("Failed to download image from FileStore: %s", e)
            return None

    def _get_mime_type(self, path: str) -> str:
        """Get MIME type from file path extension.

        Args:
            path: File path.

        Returns:
            MIME type string.
        """
        ext = path.rsplit(".", 1)[-1].lower() if "." in path else ""
        mime_types = {
            "png": "image/png",
            "jpg": "image/jpeg",
            "jpeg": "image/jpeg",
            "gif": "image/gif",
            "svg": "image/svg+xml",
        }
        return mime_types.get(ext, "image/png")

    def destroy_context(self) -> None:
        """Destroy the execution context."""
        if self.context_id is None:
            return

        if not self.config.cluster_id:
            return

        try:
            client = self._ensure_client()
            client.command_execution.destroy(
                cluster_id=self.config.cluster_id,
                context_id=self.context_id,
            )
        finally:
            self.context_id = None
