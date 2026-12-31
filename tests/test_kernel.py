"""Tests for DatabricksKernel."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import pytest
from databricks.sdk.errors import BadRequest, PermissionDenied, ResourceDoesNotExist
from databricks.sdk.service.compute import CommandStatus

from jupyter_databricks_kernel.config import Config
from jupyter_databricks_kernel.executor import DatabricksExecutor, ExecutionResult
from jupyter_databricks_kernel.kernel import DatabricksKernel
from jupyter_databricks_kernel.sync import FileCache, FileSync, SetupError, SyncStats


@pytest.fixture
def mock_kernel() -> DatabricksKernel:
    """Create a kernel with mocked dependencies."""
    with patch("jupyter_databricks_kernel.kernel.Config") as mock_config_class:
        mock_config = MagicMock()
        mock_config.validate.return_value = []
        mock_config.cluster_id = "test-cluster"
        mock_config_class.load.return_value = mock_config

        kernel = DatabricksKernel()
        kernel.iopub_socket = MagicMock()
        kernel.send_response = MagicMock()
        kernel.execution_count = 1
        return kernel


def test_serverless_missing_binding_survives_failed_progress_clear(
    mock_kernel: DatabricksKernel,
) -> None:
    from jupyter_databricks_kernel.serverless_poc import PoCError

    diagnostic = (
        "Run python -m jupyter_databricks_kernel.install --serverless-ssh "
        "--profile NAME to configure the Serverless SSH kernel"
    )
    mock_kernel._python_311_notice = None
    mock_kernel._serverless = MagicMock()

    async def execute(_code, *, on_progress, include_table):
        assert include_table
        on_progress("Connecting to Serverless")
        raise PoCError(diagnostic)

    def publish(_socket, kind, content):
        if kind == "clear_output":
            raise RuntimeError("progress clear failed")

    mock_kernel._serverless.execute = execute
    mock_kernel.send_response.side_effect = publish

    reply = asyncio.run(mock_kernel.do_execute("print(42)", silent=False))

    error = {"ename": "PoCError", "evalue": diagnostic, "traceback": []}
    assert reply == {"status": "error", "execution_count": 1, **error}
    messages = [call.args[1:] for call in mock_kernel.send_response.call_args_list]
    assert [kind for kind, _ in messages] == ["display_data", "clear_output", "error"]
    assert "Connecting to Serverless" in messages[0][1]["data"]["text/plain"]
    assert messages[1:] == [("clear_output", {"wait": False}), ("error", error)]


class TestSessionIdManagement:
    """Tests for session ID management."""

    def test_session_id_generated_on_init(self, mock_kernel: DatabricksKernel) -> None:
        """Test that session ID is generated on initialization."""
        assert mock_kernel._session_id is not None
        assert len(mock_kernel._session_id) == 8

    def test_session_id_is_unique(self) -> None:
        """Test that each kernel instance gets a unique session ID."""
        with patch("jupyter_databricks_kernel.kernel.Config") as mock_config_class:
            mock_config = MagicMock()
            mock_config.validate.return_value = []
            mock_config_class.load.return_value = mock_config

            kernel1 = DatabricksKernel()
            kernel2 = DatabricksKernel()

        assert kernel1._session_id != kernel2._session_id


class TestRestartBehavior:
    """Tests for kernel restart behavior."""

    def test_shutdown_restart_keeps_executor(
        self, mock_kernel: DatabricksKernel
    ) -> None:
        """Test that restart=True keeps the executor."""
        mock_kernel.executor = MagicMock()
        mock_kernel.file_sync = MagicMock()
        mock_kernel._initialized = True

        result = asyncio.run(mock_kernel.do_shutdown(restart=True))

        assert result["status"] == "ok"
        assert result["restart"] is True
        # Executor should NOT be destroyed on restart
        assert mock_kernel.executor is not None
        mock_kernel.executor.destroy_context.assert_not_called()

    def test_shutdown_no_restart_destroys_executor(
        self, mock_kernel: DatabricksKernel
    ) -> None:
        """Test that restart=False destroys the executor."""
        mock_kernel.executor = MagicMock()
        mock_kernel.file_sync = MagicMock()
        mock_kernel._initialized = True

        result = asyncio.run(mock_kernel.do_shutdown(restart=False))

        assert result["status"] == "ok"
        assert result["restart"] is False
        # Executor should be destroyed on full shutdown
        assert mock_kernel.executor is None

    def test_shutdown_restart_resets_initialized_flag(
        self, mock_kernel: DatabricksKernel
    ) -> None:
        """Test that restart resets the initialized flag."""
        mock_kernel._initialized = True

        asyncio.run(mock_kernel.do_shutdown(restart=True))

        assert mock_kernel._initialized is False

    def test_initialize_reuses_existing_executor(
        self, mock_kernel: DatabricksKernel
    ) -> None:
        """Test that _initialize reuses existing executor after restart."""
        # Setup: create executor and file_sync, then simulate restart
        original_executor = MagicMock()
        original_file_sync = MagicMock()
        mock_kernel.executor = original_executor
        mock_kernel.file_sync = original_file_sync
        mock_kernel._initialized = False  # Simulates post-restart state

        # Act: re-initialize
        result = mock_kernel._initialize()

        # Assert: same instances are reused
        assert result is True
        assert mock_kernel.executor is original_executor
        assert mock_kernel.file_sync is original_file_sync

    def test_restart_does_not_call_file_sync_cleanup(
        self, mock_kernel: DatabricksKernel
    ) -> None:
        """Test that restart=True does not call file_sync.cleanup()."""
        mock_kernel.executor = MagicMock()
        mock_kernel.file_sync = MagicMock()
        mock_kernel._initialized = True

        asyncio.run(mock_kernel.do_shutdown(restart=True))

        mock_kernel.file_sync.cleanup.assert_not_called()


class TestSyncFiles:
    """Tests for the kernel adapter around shared project synchronization."""

    def test_sync_files_preserves_progress_and_executor_context(
        self, mock_kernel: DatabricksKernel
    ) -> None:
        """The adapter shares its executor while retaining frontend progress."""
        executor = MagicMock(context_id="shared-context")
        executor.execute.return_value = ExecutionResult(status="ok")
        file_sync = MagicMock()
        file_sync.needs_sync.return_value = True
        stats = SyncStats(total_files=2, cluster_zip_path="/tmp/project.zip")
        progress_messages: list[str] = []
        spinner_calls: list[tuple[str, str]] = []

        def sync_and_setup(
            executor_arg: object,
            *,
            on_progress: object,
            execute_setup: object,
        ) -> SyncStats:
            assert executor_arg is executor
            assert callable(on_progress)
            assert callable(execute_setup)
            on_progress("Collecting files...")
            on_progress("Uploading (1 KB)...")
            execute_setup("Configuring paths", "setup_code")
            return stats

        def run_with_spinner(
            message: str, func: object, code: str, **kwargs: object
        ) -> ExecutionResult:
            spinner_calls.append((message, code))
            assert callable(func)
            return func(code, **kwargs)

        mock_kernel.executor = executor
        mock_kernel.file_sync = file_sync
        file_sync.sync_and_setup.side_effect = sync_and_setup

        with (
            patch.object(mock_kernel, "_send_sync_progress", progress_messages.append),
            patch.object(
                mock_kernel, "_run_with_spinner", side_effect=run_with_spinner
            ),
        ):
            success, elapsed, file_count = mock_kernel._sync_files()

        assert success is True
        assert elapsed >= 0
        assert file_count == 2
        assert progress_messages == [
            "[1/8] Collecting files...",
            "[4/8] Uploading (1 KB)...",
        ]
        assert spinner_calls == [("[5/8] Configuring paths...", "setup_code")]
        executor.create_context.assert_not_called()
        executor.execute.assert_called_once_with("setup_code", allow_reconnect=False)
        assert mock_kernel._last_cluster_zip_path == "/tmp/project.zip"

    def test_sync_files_reports_shared_setup_error(
        self, mock_kernel: DatabricksKernel
    ) -> None:
        """A shared setup failure keeps the kernel's specific error response."""
        mock_kernel.executor = MagicMock(context_id="shared-context")
        mock_kernel.file_sync = MagicMock()
        mock_kernel.file_sync.needs_sync.return_value = True
        mock_kernel.file_sync.sync_and_setup.side_effect = SetupError(
            "Extracting files", "permission denied"
        )

        success, elapsed, file_count = mock_kernel._sync_files()

        assert success is False
        assert elapsed == 0.0
        assert file_count == 0
        response = mock_kernel.send_response.call_args
        assert response.args[1] == "stream"
        assert response.args[2]["text"] == (
            "Setup failed at 'Extracting files': permission denied\n"
        )


class TestReconnectionHandling:
    """Tests for reconnection handling."""

    def test_handle_reconnection_notifies_user(
        self, mock_kernel: DatabricksKernel
    ) -> None:
        """Test that reconnection notifies the user."""
        mock_kernel.executor = MagicMock()
        mock_kernel.file_sync = MagicMock()
        mock_kernel._last_cluster_zip_path = "/tmp/test/path"

        mock_kernel._handle_reconnection()

        mock_kernel.send_response.assert_called()
        call_args = mock_kernel.send_response.call_args_list[0]
        assert "reconnected" in call_args[0][2]["text"].lower()

    def test_handle_reconnection_reruns_setup_code(
        self, mock_kernel: DatabricksKernel
    ) -> None:
        """Test that reconnection re-runs setup code."""
        from jupyter_databricks_kernel.executor import ExecutionResult

        mock_kernel.executor = MagicMock()
        mock_kernel.executor.execute.return_value = ExecutionResult(status="ok")
        mock_kernel.file_sync = MagicMock()
        mock_kernel.file_sync.get_setup_code.return_value = "setup_code"
        mock_kernel._last_cluster_zip_path = "/tmp/test/path"

        mock_kernel._handle_reconnection()

        mock_kernel.file_sync.get_setup_code.assert_called_once_with("/tmp/test/path")
        mock_kernel.executor.execute.assert_called_once_with(
            "setup_code", allow_reconnect=False
        )

    def test_handle_reconnection_warns_on_setup_error(
        self, mock_kernel: DatabricksKernel
    ) -> None:
        """Test that reconnection warns user if setup code fails."""
        from jupyter_databricks_kernel.executor import ExecutionResult

        mock_kernel.executor = MagicMock()
        mock_kernel.executor.execute.return_value = ExecutionResult(
            status="error", error="Setup failed"
        )
        mock_kernel.file_sync = MagicMock()
        mock_kernel.file_sync.get_setup_code.return_value = "setup_code"
        mock_kernel._last_cluster_zip_path = "/tmp/test/path"

        mock_kernel._handle_reconnection()

        # Check warning was sent
        calls = mock_kernel.send_response.call_args_list
        warning_sent = any("failed to restore" in str(c).lower() for c in calls)
        assert warning_sent

    def test_handle_reconnection_warns_on_exception(
        self, mock_kernel: DatabricksKernel
    ) -> None:
        """Test that reconnection warns user if setup throws exception."""
        mock_kernel.executor = MagicMock()
        mock_kernel.executor.execute.side_effect = Exception("Network error")
        mock_kernel.file_sync = MagicMock()
        mock_kernel.file_sync.get_setup_code.return_value = "setup_code"
        mock_kernel._last_cluster_zip_path = "/tmp/test/path"

        # Should not raise
        mock_kernel._handle_reconnection()

        # Check warning was sent
        calls = mock_kernel.send_response.call_args_list
        warning_sent = any("failed to restore" in str(c).lower() for c in calls)
        assert warning_sent

    def test_handle_reconnection_without_sync_path(
        self, mock_kernel: DatabricksKernel
    ) -> None:
        """Test reconnection when no sync path exists."""
        mock_kernel.executor = MagicMock()
        mock_kernel.file_sync = MagicMock()
        mock_kernel._last_cluster_zip_path = None

        # Should not raise
        mock_kernel._handle_reconnection()

        # Setup code should not be called
        mock_kernel.file_sync.get_setup_code.assert_not_called()


class TestExecuteWithReconnection:
    """Tests for execute with reconnection flag."""

    def test_execute_handles_reconnection_flag(
        self, mock_kernel: DatabricksKernel
    ) -> None:
        """Test that execute handles the reconnected flag."""
        mock_kernel._initialized = True
        mock_kernel.executor = MagicMock()
        mock_kernel.file_sync = MagicMock()
        mock_kernel.file_sync.needs_sync.return_value = False

        # Mock executor to return a result with reconnected=True
        from jupyter_databricks_kernel.executor import ExecutionResult

        mock_kernel.executor.execute.return_value = ExecutionResult(
            status="ok", output="result", reconnected=True
        )

        with patch.object(mock_kernel, "_handle_reconnection") as mock_handle:
            result = asyncio.run(mock_kernel.do_execute("print(1)", silent=False))

        mock_handle.assert_called_once()
        assert result["status"] == "ok"


class TestParseDataUrl:
    """Tests for _parse_data_url method."""

    def test_parse_valid_data_url(self, mock_kernel: DatabricksKernel) -> None:
        """Test parsing a valid Data URL."""
        data_url = "data:image/png;base64,iVBORw0KGgo="
        mime_type, base64_data = mock_kernel._parse_data_url(data_url)

        assert mime_type == "image/png"
        assert base64_data == "iVBORw0KGgo="

    def test_parse_jpeg_data_url(self, mock_kernel: DatabricksKernel) -> None:
        """Test parsing a JPEG Data URL."""
        data_url = "data:image/jpeg;base64,/9j/4AAQ="
        mime_type, base64_data = mock_kernel._parse_data_url(data_url)

        assert mime_type == "image/jpeg"
        assert base64_data == "/9j/4AAQ="

    def test_parse_invalid_data_url(self, mock_kernel: DatabricksKernel) -> None:
        """Test parsing an invalid Data URL."""
        mime_type, base64_data = mock_kernel._parse_data_url("not-a-data-url")

        assert mime_type is None
        assert base64_data is None

    def test_parse_malformed_data_url(self, mock_kernel: DatabricksKernel) -> None:
        """Test parsing a malformed Data URL."""
        mime_type, base64_data = mock_kernel._parse_data_url("data:nocomma")

        assert mime_type is None
        assert base64_data is None


class TestGenerateHtmlTable:
    """Tests for _generate_html_table method."""

    def test_generate_table_with_schema(self, mock_kernel: DatabricksKernel) -> None:
        """Test generating an HTML table with schema."""
        data = [["val1", "val2"], ["val3", "val4"]]
        schema = [{"name": "col1"}, {"name": "col2"}]

        html = mock_kernel._generate_html_table(data, schema)

        assert '<table border="1" class="dataframe">' in html
        assert "<th>col1</th>" in html
        assert "<th>col2</th>" in html
        assert "<td>val1</td>" in html
        assert "<td>val4</td>" in html

    def test_generate_table_without_schema(self, mock_kernel: DatabricksKernel) -> None:
        """Test generating an HTML table without schema."""
        data = [["val1", "val2"]]

        html = mock_kernel._generate_html_table(data, None)

        assert "<thead>" not in html
        assert "<td>val1</td>" in html

    def test_generate_table_with_none_values(
        self, mock_kernel: DatabricksKernel
    ) -> None:
        """Test generating an HTML table with None values."""
        data = [[None, "val2"]]

        html = mock_kernel._generate_html_table(data, None)

        assert "<td></td>" in html
        assert "<td>val2</td>" in html

    def test_generate_table_escapes_html(self, mock_kernel: DatabricksKernel) -> None:
        """Test that HTML characters are escaped."""
        data = [["<script>alert('xss')</script>"]]

        html = mock_kernel._generate_html_table(data, None)

        assert "&lt;script&gt;" in html
        assert "<script>" not in html


class TestProgressDisplay:
    """Tests for progress display functionality."""

    def test_serverless_progress_ignores_late_update(
        self, mock_kernel: DatabricksKernel
    ) -> None:
        import asyncio

        async def execute(code, *, on_progress, include_table):
            assert include_table is True
            on_progress("Executing cell")
            asyncio.get_running_loop().call_soon(on_progress, "Late update")
            return {"value": "42"}

        async def check():
            mock_kernel._serverless = MagicMock()
            mock_kernel._serverless.execute = execute
            mock_kernel._python_311_notice = None
            result = await mock_kernel._execute_serverless("42", silent=False)
            assert result["status"] == "ok"
            await asyncio.sleep(0)
            assert [
                call.args[1] for call in mock_kernel.send_response.call_args_list
            ] == ["display_data", "clear_output", "execute_result"]

        asyncio.run(check())

    def test_send_progress_marks_active(self, mock_kernel: DatabricksKernel) -> None:
        """Test that _send_progress marks progress as active."""
        assert mock_kernel._progress_display_id is None

        mock_kernel._send_progress("RUNNING", "RUNNING", 1.0)

        assert mock_kernel._progress_display_id is not None
        assert mock_kernel._progress_display_id.startswith("progress-")

    def test_send_progress_uses_display_data(
        self, mock_kernel: DatabricksKernel
    ) -> None:
        """Test that first _send_progress uses display_data with display_id."""
        mock_kernel._send_progress("RUNNING", "RUNNING", 1.0)

        # First call should use display_data
        calls = mock_kernel.send_response.call_args_list
        assert len(calls) == 1
        assert calls[0][0][1] == "display_data"
        content = calls[0][0][2]
        assert "transient" in content
        assert "display_id" in content["transient"]

    def test_send_progress_uses_update_display_data(
        self, mock_kernel: DatabricksKernel
    ) -> None:
        """Test that subsequent _send_progress uses update_display_data."""
        mock_kernel._send_progress("RUNNING", "RUNNING", 1.0)
        mock_kernel.send_response.reset_mock()
        mock_kernel._send_progress("RUNNING", "RUNNING", 2.0)

        # Second call should use update_display_data
        calls = mock_kernel.send_response.call_args_list
        assert len(calls) == 1
        assert calls[0][0][1] == "update_display_data"

    def test_send_progress_contains_spinner(
        self, mock_kernel: DatabricksKernel
    ) -> None:
        """Test that progress message contains spinner character."""
        from jupyter_databricks_kernel.kernel import SPINNER_CHARS

        mock_kernel._send_progress("RUNNING", "RUNNING", 1.0)

        # Get the display_data call
        call_args = mock_kernel.send_response.call_args_list[0][0]
        content = call_args[2]
        text = content["data"]["text/plain"]
        assert any(char in text for char in SPINNER_CHARS)

    def test_send_progress_contains_status(self, mock_kernel: DatabricksKernel) -> None:
        """Test that progress message contains cluster and command status."""
        mock_kernel._send_progress("RUNNING", "QUEUED", 5.0)

        # Get the display_data call
        call_args = mock_kernel.send_response.call_args_list[0][0]
        content = call_args[2]
        text = content["data"]["text/plain"]
        assert "RUNNING" in text
        assert "QUEUED" in text
        assert "5.0s" in text  # Time < 10s shows 1 decimal place

    def test_execute_sends_progress(self, mock_kernel: DatabricksKernel) -> None:
        """Test that execute sends progress during execution."""
        mock_kernel._initialized = True
        mock_kernel.executor = MagicMock()
        mock_kernel.file_sync = MagicMock()
        mock_kernel.file_sync.needs_sync.return_value = False

        from jupyter_databricks_kernel.executor import ExecutionResult

        # Capture the on_progress callback
        captured_callback = None

        def capture_execute(code, on_progress=None):
            nonlocal captured_callback
            captured_callback = on_progress
            return ExecutionResult(status="ok", output="result")

        mock_kernel.executor.execute.side_effect = capture_execute

        asyncio.run(mock_kernel.do_execute("print(1)", silent=False))

        # Verify callback was passed
        assert captured_callback is not None

    def test_execute_silent_no_progress(self, mock_kernel: DatabricksKernel) -> None:
        """Test that silent execution does not send progress."""
        mock_kernel._initialized = True
        mock_kernel.executor = MagicMock()
        mock_kernel.file_sync = MagicMock()
        mock_kernel.file_sync.needs_sync.return_value = False

        from jupyter_databricks_kernel.executor import ExecutionResult

        captured_callback = None

        def capture_execute(code, on_progress=None):
            nonlocal captured_callback
            captured_callback = on_progress
            return ExecutionResult(status="ok")

        mock_kernel.executor.execute.side_effect = capture_execute

        asyncio.run(mock_kernel.do_execute("print(1)", silent=True))

        # Verify no callback was passed
        assert captured_callback is None


class TestDisplayResults:
    """Tests for displaying different result types."""

    def test_display_image_result(self, mock_kernel: DatabricksKernel) -> None:
        """Test that images are displayed via display_data."""
        mock_kernel._initialized = True
        mock_kernel.executor = MagicMock()
        mock_kernel.file_sync = MagicMock()
        mock_kernel.file_sync.needs_sync.return_value = False

        from jupyter_databricks_kernel.executor import ExecutionResult

        mock_kernel.executor.execute.return_value = ExecutionResult(
            status="ok",
            images=["data:image/png;base64,iVBORw0KGgo="],
        )

        asyncio.run(mock_kernel.do_execute("display(plt)", silent=False))

        # Check display_data was called
        calls = mock_kernel.send_response.call_args_list
        display_calls = [
            call
            for call in calls
            if call.args[1] == "display_data" and "transient" not in call.args[2]
        ]
        assert len(display_calls) == 1
        assert "image/png" in display_calls[0][0][2]["data"]

    def test_display_multiple_images(self, mock_kernel: DatabricksKernel) -> None:
        """Test that multiple images are displayed."""
        mock_kernel._initialized = True
        mock_kernel.executor = MagicMock()
        mock_kernel.file_sync = MagicMock()
        mock_kernel.file_sync.needs_sync.return_value = False

        from jupyter_databricks_kernel.executor import ExecutionResult

        mock_kernel.executor.execute.return_value = ExecutionResult(
            status="ok",
            images=[
                "data:image/png;base64,img1=",
                "data:image/png;base64,img2=",
            ],
        )

        asyncio.run(mock_kernel.do_execute("display(figs)", silent=False))

        calls = mock_kernel.send_response.call_args_list
        display_calls = [
            call
            for call in calls
            if call.args[1] == "display_data" and "transient" not in call.args[2]
        ]
        assert len(display_calls) == 2

    def test_display_table_result(self, mock_kernel: DatabricksKernel) -> None:
        """Test that tables are displayed as HTML."""
        mock_kernel._initialized = True
        mock_kernel.executor = MagicMock()
        mock_kernel.file_sync = MagicMock()
        mock_kernel.file_sync.needs_sync.return_value = False

        from jupyter_databricks_kernel.executor import ExecutionResult

        mock_kernel.executor.execute.return_value = ExecutionResult(
            status="ok",
            table_data=[["val1", "val2"]],
            table_schema=[{"name": "col1"}, {"name": "col2"}],
        )

        asyncio.run(mock_kernel.do_execute("df.show()", silent=False))

        calls = mock_kernel.send_response.call_args_list
        display_calls = [
            call
            for call in calls
            if call.args[1] == "display_data" and "transient" not in call.args[2]
        ]
        assert len(display_calls) == 1
        assert "text/html" in display_calls[0][0][2]["data"]

    def test_silent_mode_suppresses_display(
        self, mock_kernel: DatabricksKernel
    ) -> None:
        """Test that silent mode suppresses all output."""
        mock_kernel._initialized = True
        mock_kernel.executor = MagicMock()
        mock_kernel.file_sync = MagicMock()
        mock_kernel.file_sync.needs_sync.return_value = False

        from jupyter_databricks_kernel.executor import ExecutionResult

        mock_kernel.executor.execute.return_value = ExecutionResult(
            status="ok",
            output="text output",
            images=["data:image/png;base64,abc="],
            table_data=[["val"]],
        )

        asyncio.run(mock_kernel.do_execute("code", silent=True))

        # No output should be sent
        mock_kernel.send_response.assert_not_called()


@pytest.mark.parametrize("silent", [False, True])
def test_classic_reports_unknown_execution_in_standard_reply(
    mock_kernel: DatabricksKernel, silent: bool
) -> None:
    mock_kernel._initialized = True
    mock_kernel.executor = MagicMock()
    mock_kernel.executor.execute.return_value = ExecutionResult(
        status="error", error="The command may have run", outcome_unknown=True
    )
    with patch.object(mock_kernel, "_sync_files", return_value=(True, 0.0, 0)):
        reply = asyncio.run(mock_kernel.do_execute("counter += 1", silent=silent))

    assert reply["ename"] == "UnknownExecution"
    errors = [
        call.args[2]
        for call in mock_kernel.send_response.call_args_list
        if call.args[1] == "error"
    ]
    assert errors == (
        []
        if silent
        else [
            {
                "ename": "UnknownExecution",
                "evalue": "The command may have run",
                "traceback": [],
            }
        ]
    )


@pytest.mark.parametrize(
    "rejection",
    [None, BadRequest("Command options invalid"), PermissionDenied("Access denied")],
    ids=["unknown", "known-400", "known-403"],
)
@pytest.mark.parametrize("silent", [False, True])
def test_classic_failed_submission_after_reconnect_defers_setup_to_next_cell(
    mock_kernel: DatabricksKernel,
    silent: bool,
    rejection: BadRequest | PermissionDenied | None,
) -> None:
    command = "counter += 1"
    next_command = "next_value = 2"
    setup_code = "restore_synced_sys_path()"
    commands = MagicMock()
    accepted = MagicMock(command_id="accepted")
    accepted.result.side_effect = ConnectionError("Waiter disconnected")
    completed = MagicMock(command_id="completed")
    completed.result.return_value.results = MagicMock(
        cause=None, result_type=None, data=None, summary=None
    )
    commands.execute.side_effect = [
        ResourceDoesNotExist("Context not found"),
        accepted if rejection is None else rejection,
        completed,
        completed,
    ]
    commands.command_status.side_effect = ConnectionError("Poll disconnected")
    commands.create.return_value.result.return_value.id = "new-context"
    client = MagicMock(command_execution=commands)
    config = MagicMock(cluster_id="test-cluster")
    executor = DatabricksExecutor(config, client=client)
    executor.context_id = "old-context"

    mock_kernel._python_311_notice = None
    mock_kernel._initialized = True
    mock_kernel.executor = executor
    file_sync = FileSync(config, session_id="test-session")
    file_sync._synced = True
    mock_kernel.file_sync = file_sync
    mock_kernel._last_cluster_zip_path = "/tmp/old-project.zip"
    mock_kernel._sync_info = "Previous context sync"

    def sync_project(**kwargs: object) -> SyncStats:
        assert kwargs["executor"] is executor
        assert not file_sync._synced
        file_sync._synced = True
        return SyncStats(total_files=1, cluster_zip_path="/tmp/new-project.zip")

    def run_setup(
        _message: str, execute: object, code: str, **kwargs: object
    ) -> ExecutionResult:
        assert callable(execute)
        return execute(code, **kwargs)

    with (
        patch.object(executor, "_ensure_cluster_running"),
        patch("jupyter_databricks_kernel.executor.time.sleep"),
        patch.object(
            file_sync,
            "_build_sync_plan",
            side_effect=lambda **_: MagicMock(requires_apply=not file_sync._synced),
        ),
        patch.object(file_sync, "sync", side_effect=sync_project) as upload,
        patch.object(
            file_sync,
            "get_setup_steps",
            return_value=[("Configuring paths", setup_code)],
        ) as get_steps,
        patch.object(mock_kernel, "_run_with_spinner", side_effect=run_setup),
    ):
        activity = MagicMock()
        activity.attach_mock(commands.execute, "submit")
        activity.attach_mock(upload, "upload")

        reply = asyncio.run(mock_kernel.do_execute(command, silent=silent))

        ename = "UnknownExecution" if rejection is None else "ExecutionError"
        assert reply["ename"] == ename
        assert "The execution context was recreated" in reply["evalue"]
        if rejection is not None:
            assert reply["evalue"].startswith(str(rejection))
        assert executor.context_id == "new-context"
        assert mock_kernel._sync_info is None
        assert mock_kernel._last_cluster_zip_path is None
        assert mock_kernel._sync_recovery_pending
        assert not file_sync._synced
        assert [call[0] for call in activity.mock_calls] == ["submit", "submit"]
        assert [
            (call.kwargs["context_id"], call.kwargs["command"])
            for call in commands.execute.call_args_list
        ] == [("old-context", command), ("new-context", command)]
        upload.assert_not_called()
        get_steps.assert_not_called()
        commands.destroy.assert_called_once_with(
            cluster_id="test-cluster", context_id="old-context"
        )
        commands.create.assert_called_once()
        if rejection is not None:
            accepted.result.assert_not_called()
            commands.command_status.assert_not_called()
        elif silent:
            accepted.result.assert_called_once()
            commands.command_status.assert_not_called()
        else:
            commands.command_status.assert_called_once_with(
                cluster_id="test-cluster",
                context_id="new-context",
                command_id="accepted",
            )
        iopub = [
            (call.args[1], call.args[2])
            for call in mock_kernel.send_response.call_args_list
        ]
        if not silent:
            progress = [item for item in iopub if "transient" in item[1]]
            assert progress[0][0] == "display_data"
            display_id = progress[0][1]["transient"]["display_id"]
            assert all(
                content["transient"]["display_id"] == display_id
                for _, content in progress
            )
            assert iopub[: len(progress)] == progress
            assert iopub[len(progress)] == ("clear_output", {"wait": False})
            assert iopub.count(("clear_output", {"wait": False})) == 1
            iopub = iopub[len(progress) + 1 :]
        assert iopub == (
            []
            if silent
            else [
                (
                    "stream",
                    {
                        "name": "stderr",
                        "text": "Session reconnected. Variables have been reset.\n",
                    },
                ),
                (
                    "error",
                    {
                        "ename": ename,
                        "evalue": reply["evalue"],
                        "traceback": [],
                    },
                ),
            ]
        )

        next_reply = asyncio.run(mock_kernel.do_execute(next_command, silent=True))

    assert next_reply["status"] == "ok"
    assert [call[0] for call in activity.mock_calls] == [
        "submit",
        "submit",
        "upload",
        "submit",
        "submit",
    ]
    assert [
        (call.kwargs["context_id"], call.kwargs["command"])
        for call in commands.execute.call_args_list[2:]
    ] == [("new-context", setup_code), ("new-context", next_command)]
    get_steps.assert_called_once_with("/tmp/new-project.zip")
    assert mock_kernel._last_cluster_zip_path == "/tmp/new-project.zip"
    assert not mock_kernel._sync_recovery_pending


@pytest.mark.parametrize("setup_raises", [False, True], ids=["setup-error", "timeout"])
def test_classic_initial_sync_failure_requires_an_explicit_retry(
    mock_kernel: DatabricksKernel,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    setup_raises: bool,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    source = project / "project.py"
    source.write_text("value = 42\n")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(mock_kernel, "_python_311_notice", None)

    directory = "/tmp/jupyter_databricks_kernel_test-session"
    client = MagicMock()
    upload = client.command_execution.execute
    upload.return_value.result.return_value = MagicMock(
        status=CommandStatus.FINISHED,
        results=MagicMock(cause=None, data=directory),
    )
    config = Config(cluster_id="test-cluster", base_path=project)
    file_sync = FileSync(config, session_id="test-session", client=client)
    steps = [code for _, code in file_sync.get_setup_steps(f"{directory}/project.zip")]
    ok = ExecutionResult(status="ok", output="")
    failure = (
        OSError("Setup timed out")
        if setup_raises
        else ExecutionResult(status="error", error="Setup failed")
    )
    executor = MagicMock(context_id="shared-context")
    executor.execute.side_effect = (
        [ok] * (len(steps) - 1) + [failure] + [ok] * (len(steps) + 1)
    )
    mock_kernel._initialized = True
    mock_kernel.executor = executor
    mock_kernel.file_sync = file_sync
    code = "value = 42"

    def run_setup(
        _message: str, execute: object, setup_code: str, **kwargs: object
    ) -> ExecutionResult:
        assert callable(execute)
        return execute(setup_code, **kwargs)

    setup_calls = [call(step, allow_reconnect=False) for step in steps]
    with patch.object(mock_kernel, "_run_with_spinner", side_effect=run_setup):
        failed = asyncio.run(mock_kernel.do_execute(code, silent=True))

        assert failed["ename"] == "SyncError"
        assert upload.call_count == 2
        assert executor.execute.call_args_list == setup_calls
        assert not FileCache(project).cache_path.exists()
        assert not file_sync._synced
        assert mock_kernel._sync_recovery_pending

        retried = asyncio.run(mock_kernel.do_execute(code, silent=True))

    assert source.read_text() == "value = 42\n"
    assert retried["status"] == "ok"
    assert not FileCache(project).has_any_changed([source])
    assert file_sync._synced
    assert upload.call_count == 4
    assert executor.execute.call_args_list == [
        *setup_calls,
        *setup_calls,
        call(code, on_progress=None),
    ]
    assert not mock_kernel._sync_recovery_pending


@pytest.mark.parametrize(
    "failure",
    [OSError("Transfer disconnected"), SetupError("Configuring paths", "Failed")],
    ids=["transfer", "setup"],
)
def test_classic_failed_recovery_sync_prevents_next_cell(
    mock_kernel: DatabricksKernel, failure: Exception
) -> None:
    mock_kernel._initialized = True
    mock_kernel.executor = MagicMock(context_id="new-context")
    file_sync = FileSync(MagicMock(), session_id="test-session")
    mock_kernel.file_sync = file_sync
    mock_kernel._sync_recovery_pending = True

    def fail_sync(*args: object, **kwargs: object) -> None:
        file_sync._synced = True
        raise failure

    with patch.object(file_sync, "sync_and_setup", side_effect=fail_sync):
        reply = asyncio.run(mock_kernel.do_execute("next_value = 2", silent=False))

    assert reply["ename"] == "SyncError"
    mock_kernel.executor.execute.assert_not_called()
    assert mock_kernel._sync_recovery_pending
    assert not file_sync._synced


def test_classic_cold_silent_runs_setup_without_progress(
    mock_kernel: DatabricksKernel,
) -> None:
    assert not mock_kernel._initialized
    assert mock_kernel.executor is None and mock_kernel.file_sync is None
    events = []
    executor = MagicMock()
    file_sync = MagicMock()

    def sync_and_setup(executor_arg, *, on_progress, execute_setup):
        assert executor_arg is executor
        events.append("sync")
        if on_progress is not None:
            on_progress("Collecting files...")
        execute_setup("Configuring paths", "setup")
        return None

    def execute(code, **options):
        events.append(code)
        if code == "setup":
            assert options == {"allow_reconnect": False}
        else:
            assert options == {"on_progress": None}
        return ExecutionResult(status="ok")

    file_sync.sync_and_setup.side_effect = sync_and_setup
    executor.execute.side_effect = execute
    mock_kernel._kernel_config.validate.side_effect = lambda: (
        events.append("init") or []
    )
    with (
        patch(
            "jupyter_databricks_kernel.kernel.DatabricksExecutor", return_value=executor
        ),
        patch("jupyter_databricks_kernel.kernel.FileSync", return_value=file_sync),
        patch.object(
            mock_kernel, "_run_with_spinner", wraps=mock_kernel._run_with_spinner
        ) as spinner,
        patch.object(
            mock_kernel, "_send_sync_progress", wraps=mock_kernel._send_sync_progress
        ) as progress,
    ):
        reply = asyncio.run(mock_kernel.do_execute("cell", silent=True))

    assert reply["status"] == "ok"
    assert mock_kernel._initialized
    assert events == ["init", "sync", "setup", "cell"]
    assert executor.execute.call_count == 2
    spinner.assert_not_called()
    progress.assert_not_called()
    mock_kernel.send_response.assert_not_called()


@pytest.mark.parametrize(
    "outcome", ["ok", "init-error", "sync-error", "unknown", "interrupt"]
)
def test_classic_progress_finishes_before_output(
    mock_kernel: DatabricksKernel, outcome: str
) -> None:
    executor = MagicMock()
    file_sync = MagicMock()
    mock_kernel._python_311_notice = "notice"
    if outcome == "init-error":
        mock_kernel._kernel_config.validate.return_value = ["invalid configuration"]
    if outcome == "sync-error":
        file_sync.sync_and_setup.side_effect = SetupError("setup", "failed")
    else:
        file_sync.sync_and_setup.return_value = None

    def execute(code, *, on_progress):
        assert code == "cell"
        on_progress("RUNNING", "RUNNING", 0.1)
        if outcome == "interrupt":
            raise KeyboardInterrupt
        if outcome == "unknown":
            return ExecutionResult(
                status="error", error="unknown", outcome_unknown=True
            )
        return ExecutionResult(status="ok", output="result")

    executor.execute.side_effect = execute
    with (
        patch(
            "jupyter_databricks_kernel.kernel.DatabricksExecutor", return_value=executor
        ),
        patch("jupyter_databricks_kernel.kernel.FileSync", return_value=file_sync),
    ):
        if outcome == "interrupt":
            with pytest.raises(KeyboardInterrupt):
                asyncio.run(mock_kernel.do_execute("cell", silent=False))
        else:
            reply = asyncio.run(mock_kernel.do_execute("cell", silent=False))
            assert reply["status"] == ("ok" if outcome == "ok" else "error")
            if outcome == "unknown":
                assert reply["ename"] == "UnknownExecution"

    from nbclient import NotebookClient
    from nbformat.v4 import new_code_cell, new_notebook

    calls = [call.args[1:] for call in mock_kernel.send_response.call_args_list]
    (finish,) = [
        index for index, (kind, _) in enumerate(calls) if kind == "clear_output"
    ]
    assert calls[finish][1] == {"wait": False}
    progress = calls[:finish]
    assert progress[0][0] == "display_data"
    assert "Initializing connection" in progress[0][1]["data"]["text/plain"]
    assert len({message["transient"]["display_id"] for _, message in progress}) == 1
    assert all(kind == "update_display_data" for kind, _ in progress[1:])
    assert all(message["data"]["text/plain"] for _, message in progress)

    cell = new_code_cell("cell")
    notebook_client = NotebookClient(new_notebook(cells=[cell]))
    notebook_client.clear_before_next_output = False
    for kind, message in calls:
        notebook_client.process_message(
            {
                "msg_type": kind,
                "header": {"msg_type": kind},
                "content": message,
                "parent_header": {"msg_id": "cell"},
            },
            cell,
            0,
        )
    assert cell.outputs[0].output_type == "stream"
    assert "FutureWarning: notice" in cell.outputs[0].text
    assert mock_kernel._python_311_notice is None
    if outcome == "interrupt":
        assert len(cell.outputs) == 1
    else:
        assert len(cell.outputs) == 2
        persisted = cell.outputs[1]
        if outcome == "unknown":
            assert persisted.output_type == "error"
            assert persisted.ename == "UnknownExecution"
        else:
            assert persisted.output_type == "stream"
            if outcome == "ok":
                assert (persisted.name, persisted.text) == ("stdout", "result")
            else:
                assert persisted.name == "stderr"
                expected = (
                    "Configuration error:"
                    if outcome == "init-error"
                    else "Setup failed"
                )
                assert expected in persisted.text
    assert executor.execute.call_count == (
        0 if outcome in {"init-error", "sync-error"} else 1
    )
    assert mock_kernel._progress_display_id is None
    assert mock_kernel._spinner_index == 0
    assert mock_kernel._sync_info is None


@pytest.mark.parametrize("failure", ["invalid-config", "setup-error", "sync-error"])
def test_classic_silent_failure_emits_no_iopub(
    mock_kernel: DatabricksKernel, failure: str
) -> None:
    if failure == "invalid-config":
        mock_kernel._kernel_config.validate.return_value = ["invalid"]
        expected = ("ConfigurationError", "Failed to initialize Databricks connection")
    else:
        mock_kernel._initialized = True
        mock_kernel.executor = MagicMock()
        mock_kernel.file_sync = MagicMock()
        error = (
            SetupError("setup", "failed")
            if failure == "setup-error"
            else RuntimeError("sync failed")
        )
        mock_kernel.file_sync.sync_and_setup.side_effect = error
        mock_kernel._sync_recovery_pending = True
        expected = ("SyncError", "File sync failed")

    reply = asyncio.run(mock_kernel.do_execute("cell", silent=True))

    assert reply["status"] == "error"
    assert (reply["ename"], reply["evalue"]) == expected
    mock_kernel.send_response.assert_not_called()
    if failure != "invalid-config":
        mock_kernel.executor.execute.assert_not_called()
        mock_kernel.file_sync.invalidate_context_setup.assert_called_once_with()
        assert mock_kernel._sync_recovery_pending


@pytest.mark.parametrize(
    ("reconnect", "terminal_send_fails"), [(True, False), (True, True), (False, True)]
)
def test_classic_terminal_progress_preserves_outcome(
    mock_kernel: DatabricksKernel, reconnect: bool, terminal_send_fails: bool
) -> None:
    mock_kernel._initialized = True
    mock_kernel.executor = MagicMock()
    mock_kernel.file_sync = MagicMock()
    mock_kernel.file_sync.sync_and_setup.return_value = None
    mock_kernel._sync_info = "previous sync"
    mock_kernel._last_cluster_zip_path = "/tmp/previous.zip"
    mock_kernel._python_311_notice = None
    activity = []

    def invalidate() -> None:
        activity.append(("invalidate", None))

    def execute(code, *, on_progress):
        activity.append(("execute", code))
        on_progress("RUNNING", "RUNNING", 0.1)
        if reconnect:
            return ExecutionResult(
                status="error", error="unknown", reconnected=True, outcome_unknown=True
            )
        return ExecutionResult(status="ok", output="original output")

    def send(_socket, kind, content) -> None:
        activity.append((kind, content))
        if terminal_send_fails and kind == "clear_output":
            raise OSError("terminal progress transport failed")

    mock_kernel.executor.execute.side_effect = execute
    mock_kernel.send_response.side_effect = send
    mock_kernel.file_sync.invalidate_context_setup.side_effect = invalidate

    reply = asyncio.run(mock_kernel.do_execute("cell", silent=False))

    mock_kernel.executor.execute.assert_called_once()
    events = [
        (index, kind, content)
        for index, (kind, content) in enumerate(activity)
        if kind in {"display_data", "update_display_data"}
    ]
    assert events[0][1] == "display_data"
    assert all(kind == "update_display_data" for _, kind, _ in events[1:])
    assert len({content["transient"]["display_id"] for _, _, content in events}) == 1
    dispatch = [
        index
        for index, _, content in events
        if "Dispatching command" in content["data"]["text/plain"]
    ]
    terminal = [
        index for index, (kind, _) in enumerate(activity) if kind == "clear_output"
    ]
    assert len(dispatch) == len(terminal) == 1
    assert dispatch[0] < activity.index(("execute", "cell")) < terminal[0]
    if reconnect:
        assert terminal[0] < activity.index(("invalidate", None))
        assert terminal[0] < next(
            index for index, (kind, _) in enumerate(activity) if kind == "error"
        )
        assert reply["status"] == "error"
        assert reply["ename"] == "UnknownExecution"
        mock_kernel.file_sync.invalidate_context_setup.assert_called_once_with()
        assert mock_kernel._sync_recovery_pending
        assert mock_kernel._last_cluster_zip_path is None
    else:
        assert reply["status"] == "ok"
        assert terminal[0] < activity.index(
            ("stream", {"name": "stdout", "text": "original output"})
        )
    assert mock_kernel._progress_display_id is None
    assert mock_kernel._spinner_index == 0
    assert mock_kernel._sync_info is None


@pytest.mark.parametrize("raises", [False, True])
@pytest.mark.parametrize("silent", [False, True])
def test_classic_known_reconnect_restore_failure_respects_silent(
    mock_kernel: DatabricksKernel,
    caplog: pytest.LogCaptureFixture,
    silent: bool,
    raises: bool,
) -> None:
    mock_kernel._initialized = True
    mock_kernel._python_311_notice = None
    mock_kernel.executor = MagicMock()
    mock_kernel.file_sync = MagicMock()
    mock_kernel.file_sync.sync_and_setup.return_value = None
    mock_kernel.file_sync.get_setup_code.return_value = "restore"
    mock_kernel._last_cluster_zip_path = "/tmp/previous.zip"
    restore_failure = (
        RuntimeError("restore raised")
        if raises
        else ExecutionResult(status="error", error="restore rejected")
    )
    mock_kernel.executor.execute.side_effect = [
        ExecutionResult(status="ok", output="result", reconnected=True),
        restore_failure,
    ]

    reply = asyncio.run(mock_kernel.do_execute("cell", silent=silent))

    assert reply["status"] == "ok"
    assert [call.args for call in mock_kernel.executor.execute.call_args_list] == [
        ("cell",),
        ("restore",),
    ]
    assert mock_kernel.executor.execute.call_args_list[1].kwargs == {
        "allow_reconnect": False
    }
    assert "Failed to restore sys.path:" in caplog.text
    if silent:
        mock_kernel.send_response.assert_not_called()
    else:
        outputs = [
            (call.args[2]["name"], call.args[2]["text"])
            for call in mock_kernel.send_response.call_args_list
            if call.args[1] == "stream"
        ]
        assert outputs[0] == (
            "stderr",
            "Session reconnected. Variables have been reset.\n",
        )
        assert outputs[1][0] == "stderr"
        assert "Warning: Failed to restore sys.path:" in outputs[1][1]
        assert outputs[2:] == [("stdout", "result")]


@pytest.mark.parametrize("outcome", ["ok", "unknown", "interrupt"])
def test_classic_notice_publication_failure_preserves_outcome(mock_kernel, outcome):
    mock_kernel._initialized = True
    mock_kernel._python_311_notice = "notice"
    mock_kernel.file_sync = MagicMock()
    mock_kernel.file_sync.sync_and_setup.return_value = None
    mock_kernel.executor = MagicMock()
    if outcome == "interrupt":
        mock_kernel.executor.execute.side_effect = KeyboardInterrupt
    else:
        mock_kernel.executor.execute.return_value = (
            ExecutionResult(status="ok", output="result")
            if outcome == "ok"
            else ExecutionResult(
                status="error", error="unknown", reconnected=True, outcome_unknown=True
            )
        )

    def publish(_socket, kind, content):
        if kind == "stream" and "FutureWarning: notice" in content["text"]:
            raise OSError("notice transport failed")

    mock_kernel.send_response.side_effect = publish
    if outcome == "interrupt":
        with pytest.raises(KeyboardInterrupt):
            asyncio.run(mock_kernel.do_execute("cell", silent=False))
    else:
        result = asyncio.run(mock_kernel.do_execute("cell", silent=False))
        if outcome == "unknown":
            assert result["ename"] == "UnknownExecution"
            assert mock_kernel._sync_recovery_pending
            mock_kernel.file_sync.invalidate_context_setup.assert_called_once_with()
        else:
            assert result["status"] == "ok"

    mock_kernel.executor.execute.assert_called_once()
    assert mock_kernel._python_311_notice is None
    messages = [call.args[1:] for call in mock_kernel.send_response.call_args_list]
    assert sum(kind == "clear_output" for kind, _ in messages) == 1
    assert (
        sum(
            kind == "stream" and "FutureWarning: notice" in content["text"]
            for kind, content in messages
        )
        == 1
    )
