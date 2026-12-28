"""Library helpers for Databricks code execution."""

from __future__ import annotations

import json
import logging
import os
import shutil
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from .sync import FileSync

if TYPE_CHECKING:
    from .config import Config
    from .executor import DatabricksExecutor, ExecutionResult

RunFormat = Literal["py", "db-py", "ipynb"]
PACKAGE_LOGGER_NAME = "jupyter_databricks_kernel"
CLI_LOG_HANDLER_NAME = "jupyter_databricks_kernel.cli"


def configure_cli_logging() -> None:
    """Configure runner logging from the optional log-level environment value."""
    level_name = os.environ.get("JUPYTER_DATABRICKS_KERNEL_LOG_LEVEL")
    if not level_name:
        return

    level = getattr(logging, level_name.upper(), None)
    if not isinstance(level, int):
        return

    package_logger = logging.getLogger(PACKAGE_LOGGER_NAME)
    package_logger.setLevel(level)
    package_logger.propagate = False

    for handler in package_logger.handlers:
        if handler.get_name() == CLI_LOG_HANDLER_NAME:
            handler.setLevel(level)
            return

    handler = logging.StreamHandler()
    handler.set_name(CLI_LOG_HANDLER_NAME)
    handler.setLevel(level)
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    )
    package_logger.addHandler(handler)


def prepare_project(config: Config, executor: DatabricksExecutor) -> FileSync:
    """Synchronize the configured project and prepare it on the driver."""
    file_sync = FileSync(config, uuid.uuid4().hex[:8], caller="databricks-run")
    try:
        file_sync.sync_and_setup(executor)
    except Exception:
        file_sync.cleanup()
        raise
    return file_sync


def detect_run_format(
    path: Path, explicit_format: RunFormat | None = None
) -> RunFormat:
    """Detect the runner format for a path.

    Args:
        path: File path to dispatch.
        explicit_format: Optional user-selected format.

    Returns:
        The runner format.

    Raises:
        ValueError: If the file extension cannot be dispatched.
    """
    if explicit_format is not None:
        return explicit_format
    if path.suffix == ".ipynb":
        return "ipynb"
    if path.name.endswith(".db.py"):
        return "db-py"
    if path.suffix == ".py":
        return "py"
    raise ValueError(
        f"Cannot infer runner format for '{path}'. "
        "Use --format py, --format db-py, or --format ipynb."
    )


def run_file(
    path: Path,
    executor: DatabricksExecutor,
    timeout: timedelta | None = None,
    explicit_format: RunFormat | None = None,
    inplace: bool = False,
) -> ExecutionResult:
    """Execute a supported runner input file.

    Args:
        path: Input file path.
        executor: Initialized DatabricksExecutor with an active context.
        timeout: Execution timeout.
        explicit_format: Optional format override.
        inplace: Whether to write notebook outputs back to an ipynb file.

    Returns:
        ExecutionResult from the selected runner.

    Raises:
        ValueError: If the format is unsupported or inplace is invalid.
    """
    run_format = detect_run_format(path, explicit_format)
    if inplace and run_format != "ipynb":
        raise ValueError("--inplace is only supported for ipynb inputs")
    if run_format == "py":
        return run_py(path, executor, timeout=timeout)
    if run_format == "db-py":
        return run_db_py(path, executor, timeout=timeout)
    if inplace:
        return _run_ipynb_inplace(path, executor, timeout=timeout)
    return run_ipynb(path, executor, timeout=timeout)


def run_py(
    path: Path,
    executor: DatabricksExecutor,
    timeout: timedelta | None = None,
) -> ExecutionResult:
    """Execute a plain Python file on the Databricks cluster.

    Args:
        path: Path to the .py file to execute.
        executor: Initialized DatabricksExecutor with an active context.
        timeout: Execution timeout (default: COMMAND_EXECUTION_TIMEOUT).

    Returns:
        ExecutionResult from the cluster.
    """
    code = path.read_text(encoding="utf-8")
    return executor.execute(code, timeout=timeout)


def run_db_py(
    path: Path,
    executor: DatabricksExecutor,
    timeout: timedelta | None = None,
) -> ExecutionResult:
    """Execute a Databricks notebook .py file on the cluster.

    Databricks .py notebooks are valid Python; magic command splitting
    (e.g. %run, %pip) is deferred to a future milestone.

    Args:
        path: Path to the Databricks .py notebook file.
        executor: Initialized DatabricksExecutor with an active context.
        timeout: Execution timeout (default: COMMAND_EXECUTION_TIMEOUT).

    Returns:
        ExecutionResult from the cluster.
    """
    code = path.read_text(encoding="utf-8")
    return executor.execute(code, timeout=timeout)


def run_ipynb(
    path: Path,
    executor: DatabricksExecutor,
    timeout: timedelta | None = None,
) -> ExecutionResult:
    """Execute all code cells of a notebook and return combined output.

    To write cell outputs back to the notebook, use run_file with inplace=True.

    Args:
        path: Path to the .ipynb notebook to execute.
        executor: Initialized DatabricksExecutor with an active context.
        timeout: Execution timeout per cell (default: COMMAND_EXECUTION_TIMEOUT).

    Returns:
        Summary ExecutionResult with combined output from all cells.
    """
    with open(path, encoding="utf-8") as f:
        notebook: dict[str, Any] = json.load(f)

    cells = notebook.get("cells", [])
    combined_output: list[str] = []
    last_result = None

    for cell in cells:
        if cell.get("cell_type") != "code":
            continue
        source = cell.get("source", "")
        if isinstance(source, list):
            source = "".join(source)
        if not source.strip():
            continue

        result = executor.execute(source, timeout=timeout)
        last_result = result

        if result.output:
            combined_output.append(result.output)
        if result.error:
            combined_output.append(f"ERROR: {result.error}")

    from .executor import ExecutionResult

    if last_result is None:
        return ExecutionResult(status="ok", output="(no code cells)")

    return ExecutionResult(
        status=last_result.status,
        output="\n".join(combined_output) if combined_output else None,
        error=last_result.error,
    )


def _run_ipynb_inplace(
    path: Path,
    executor: DatabricksExecutor,
    timeout: timedelta | None = None,
) -> ExecutionResult:
    """Execute notebook cells and write outputs back into the notebook file.

    Saves a backup at <path>.bak before mutating; restores on exception.

    Args:
        path: Path to the .ipynb notebook to execute in-place.
        executor: Initialized DatabricksExecutor with an active context.
        timeout: Execution timeout per cell (default: COMMAND_EXECUTION_TIMEOUT).

    Returns:
        Summary ExecutionResult with combined output from all cells.
    """
    backup = path.with_suffix(path.suffix + ".bak")
    shutil.copy2(path, backup)

    try:
        with open(path, encoding="utf-8") as f:
            notebook: dict[str, Any] = json.load(f)

        cells = notebook.get("cells", [])
        combined_output: list[str] = []
        last_result = None

        for cell in cells:
            if cell.get("cell_type") != "code":
                continue
            source = cell.get("source", "")
            if isinstance(source, list):
                source = "".join(source)
            if not source.strip():
                continue

            result = executor.execute(source, timeout=timeout)
            last_result = result

            cell_outputs: list[dict[str, Any]] = []
            if result.output:
                combined_output.append(result.output)
                cell_outputs.append(
                    {
                        "output_type": "stream",
                        "name": "stdout",
                        "text": result.output,
                    }
                )
            if result.error:
                combined_output.append(f"ERROR: {result.error}")
                cell_outputs.append(
                    {
                        "output_type": "error",
                        "ename": "ExecutionError",
                        "evalue": result.error,
                        "traceback": result.traceback or [],
                    }
                )
            cell["outputs"] = cell_outputs

        with open(path, "w", encoding="utf-8") as f:
            json.dump(notebook, f, indent=1, ensure_ascii=False)

        backup.unlink()

        from .executor import ExecutionResult

        if last_result is None:
            return ExecutionResult(status="ok", output="(no code cells)")

        return ExecutionResult(
            status=last_result.status,
            output="\n".join(combined_output) if combined_output else None,
            error=last_result.error,
        )

    except Exception:
        shutil.copy2(backup, path)
        backup.unlink()
        raise


def write_output(
    result: ExecutionResult, path: Path, output_dir: str = ".cache/outputs"
) -> Path:
    """Write an ExecutionResult to <output_dir>/<path.stem>.<timestamp>.output.md.

    The output directory is created (including parents) if it does not exist.

    Args:
        result: The ExecutionResult to write.
        path: The source file path (used to derive the output filename).
        output_dir: Directory to write output file into (default: ".cache/outputs").

    Returns:
        Path to the written output file.
    """
    outputs_dir = Path(output_dir)
    outputs_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    out_path = outputs_dir / f"{path.name}.{timestamp}.output.md"

    lines: list[str] = [
        f"# Output: {path.name}",
        "",
        f"**Status:** {result.status}",
    ]

    if result.output is not None:
        lines += ["", "## Output", "", result.output]

    if result.error is not None:
        lines += ["", "## Error", "", result.error]

    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_path


if __name__ == "__main__":
    raise SystemExit(
        "The Databricks runner CLI has been removed. "
        "Run a notebook with jupyter execute."
    )
