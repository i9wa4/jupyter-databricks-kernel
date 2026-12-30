"""Local SDK double for the installed Classic Jupyter kernel."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
from dataclasses import dataclass
from datetime import timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from databricks.sdk.service import compute

VIRTUAL_ROOT = "/tmp/jupyter_databricks_kernel_"


@dataclass
class Waiter:
    response: compute.ContextStatusResponse | compute.CommandStatusResponse
    command_id: str | None = None

    def result(
        self, timeout: timedelta | None = None
    ) -> compute.ContextStatusResponse | compute.CommandStatusResponse:
        return self.response


class Commands:
    def __init__(self, root: Path, audit: Path) -> None:
        self.root = root
        self.audit = audit
        self.context: str | None = None
        self.namespace: dict[str, Any] = {}
        self.path = sys.path[:]
        self.cwd = Path.cwd()
        self.responses: dict[str, compute.CommandStatusResponse] = {}

    def record(self, **event: Any) -> None:
        with self.audit.open("a") as stream:
            stream.write(json.dumps(event) + "\n")

    def create(self, *, cluster_id: str, language: compute.Language) -> Waiter:
        assert cluster_id == "synthetic-classic" and language == compute.Language.PYTHON
        assert self.context is None
        self.context = uuid4().hex
        self.record(context=self.context)
        return Waiter(compute.ContextStatusResponse(id=self.context))

    def execute(
        self,
        *,
        cluster_id: str,
        context_id: str,
        language: compute.Language,
        command: str,
    ) -> Waiter:
        assert cluster_id == "synthetic-classic" and context_id == self.context
        assert language == compute.Language.PYTHON
        if "_parity_state" in command:
            self.record(dispatched=context_id)
        stdout = io.StringIO()
        cwd, path = Path.cwd(), sys.path
        try:
            os.chdir(self.cwd)
            sys.path = self.path
            # Map the generated driver upload path to owned local storage.
            local_root = str(self.root / "jupyter_databricks_kernel_")
            local_code = command.replace(VIRTUAL_ROOT, local_root)
            try:
                with contextlib.redirect_stdout(stdout):
                    exec(local_code, self.namespace)  # noqa: S102 - synthetic commands only
            except ValueError as error:
                assert str(error) == "synthetic Classic notebook failure"
                detail = "ValueError: synthetic Classic notebook failure"
                response = compute.CommandStatusResponse(
                    status=compute.CommandStatus.ERROR,
                    results=compute.Results(cause=detail, summary=detail),
                )
            else:
                self.cwd = Path.cwd()
                self.path = sys.path
                data = stdout.getvalue().replace(local_root, VIRTUAL_ROOT)
                response = compute.CommandStatusResponse(
                    status=compute.CommandStatus.FINISHED,
                    results=compute.Results(
                        result_type=compute.ResultType.TEXT, data=data
                    ),
                )
        finally:
            sys.path = path
            os.chdir(cwd)
        if "_parity_state" in command and not response.results.cause:
            module = sys.modules["_parity_values"]
            assert Path(module.__file__).resolve().parent == self.root / "extracted"
        command_id = uuid4().hex
        self.responses[command_id] = response
        return Waiter(response, command_id)

    def command_status(
        self, *, cluster_id: str, context_id: str, command_id: str
    ) -> compute.CommandStatusResponse:
        assert cluster_id == "synthetic-classic" and context_id == self.context
        return self.responses[command_id]

    def destroy(self, *, cluster_id: str, context_id: str) -> None:
        assert cluster_id == "synthetic-classic" and context_id == self.context
        self.record(destroyed=context_id)


def install() -> None:
    from jupyter_databricks_kernel import executor, sync

    root = Path(os.environ["JDK_CLASSIC_TEST_ROOT"])
    commands = Commands(root, Path(os.environ["JDK_CLASSIC_TEST_AUDIT"]))

    def get_cluster(cluster_id: str) -> compute.ClusterDetails:
        assert cluster_id == "synthetic-classic"
        return compute.ClusterDetails(state=compute.State.RUNNING)

    def bind(role: str, *, product: str, product_version: str) -> SimpleNamespace:
        commands.record(bound=role)
        return SimpleNamespace(
            config=SimpleNamespace(host="https://example.test"),
            clusters=SimpleNamespace(get=get_cluster),
            command_execution=commands,
        )

    executor_client = partial(bind, "executor")
    file_sync_client = partial(bind, "sync")
    executor.WorkspaceClient = executor_client  # type: ignore[assignment]
    sync.WorkspaceClient = file_sync_client  # type: ignore[assignment]
    assert executor.WorkspaceClient is executor_client
    assert sync.WorkspaceClient is file_sync_client
    commands.record(bootstrap=["executor", "sync"])
