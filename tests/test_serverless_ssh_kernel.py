"""Exercise the normal opt-in Jupyter kernel using only a fake CLI and Spark."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Any

import nbformat
import pytest
from jupyter_client import BlockingKernelClient, KernelManager
from nbclient import NotebookClient

from jupyter_databricks_kernel import serverless_ssh
from jupyter_databricks_kernel.config import Config, SyncConfig
from jupyter_databricks_kernel.install import install_kernel
from jupyter_databricks_kernel.install import main as install_main
from jupyter_databricks_kernel.serverless_poc import PoCError, UnknownExecution
from jupyter_databricks_kernel.serverless_profile import CLILaunch, binding_path

FAKE_CLI = r"""
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path
from threading import Thread

args = sys.argv[1:]
workspace_host = os.environ.get("TEST_WORKSPACE_HOST", "https://example.test")
config = Path(os.environ["DATABRICKS_CONFIG_FILE"])
assert config.parent == Path.cwd()
assert config.stat().st_mode & 0o777 == 0o600
assert Path.cwd().stat().st_mode & 0o777 == 0o700
assert Path(os.environ["DATABRICKS_CLI_PATH"]).resolve() == Path(__file__).resolve()
assert (Path.cwd() / "databricks").resolve() == Path(__file__).resolve()
assert os.environ["DATABRICKS_AUTH_STORAGE"] == "secure"
assert os.environ["DATABRICKS_CONFIG_PROFILE"] == "fake-profile"
assert os.environ["DATABRICKS_HOST"] == workspace_host
assert os.environ["DATABRICKS_AUTH_TYPE"] == "databricks-cli"
assert "DATABRICKS_TOKEN" not in os.environ
assert "DATABRICKS_BUNDLE_ENV" not in os.environ
projected = config.read_text()
assert "ambient-profile" not in projected
assert "ambient-secret" not in projected
assert "account_id" not in projected and "workspace_id" not in projected
assert "DATABRICKS_ACCOUNT_ID" not in os.environ
assert "DATABRICKS_WORKSPACE_ID" not in os.environ
if args[:2] == ["auth", "describe"]:
    assert args[2:] == ["--profile", "fake-profile", "-o", "json"]
    if os.environ.get("TEST_BLOCK_IDENTITY") == "1":
        audit = Path(os.environ["TEST_SSH_AUDIT"])
        def record_identity(event, **values):
            with audit.open("a") as log:
                log.write(json.dumps({"identity": event, **values}) + chr(10))
        def stop_identity(*_):
            record_identity("stopping", projection=config.is_file())
            time.sleep(0.12)
            record_identity("exiting", projection=config.is_file())
            print(json.dumps({
                "status": "success",
                "details": {
                    "auth_type": "databricks-cli",
                    "host": workspace_host + "/",
                },
            }), flush=True)
            sys.exit(0)
        signal.signal(signal.SIGTERM, stop_identity)
        record_identity("blocked", pid=os.getpid(), config=str(config))
        time.sleep(20)
    print(json.dumps({
        "status": os.environ.get("TEST_AUTH_STATUS", "success"),
        "details": {"auth_type": "databricks-cli", "host": workspace_host + "/"},
    }))
    sys.exit(0)
if args[:2] == ["current-user", "me"]:
    assert args[2:] == ["--profile", "fake-profile", "-o", "json"]
    if os.environ.get("TEST_BLOCK_IDENTITY") == "1":
        audit = Path(os.environ["TEST_SSH_AUDIT"])
        with audit.open("a") as log:
            log.write(json.dumps({"identity": "second"}) + chr(10))
    print(json.dumps({
        "id": os.environ.get("TEST_CLI_PRINCIPAL", "12345"),
        "userName": "fake-user",
        "active": True,
    }))
    sys.exit(0)
assert args[:4] == ["ssh", "connect", "--profile", "fake-profile"], args
assert args[-2] == "--"
assert args.count("--name") == 1
name = args[args.index("--name") + 1]
assert re.fullmatch(r"jdk-[a-z2-7]{18}", name)
assert len(name) <= len("databricks-cpu-00000000")
assert re.fullmatch(r"[A-Za-z0-9_.@-]{1,128}", f"fake-user-{name}-ssh-tunnel-keys")
audit = Path(os.environ["TEST_SSH_AUDIT"])

def record(**values):
    with audit.open("a") as log:
        log.write(json.dumps(values) + "\n")

record(cli=os.getpid(), connection_name=name)
stall = os.environ.get("TEST_STALL_TRANSPORT")
keep_pipe_open = os.environ.get("TEST_KEEP_TRANSPORT_OPEN") == "1"
if keep_pipe_open:
    signal.signal(signal.SIGTERM, lambda *_: None)
if stall == "startup":
    time.sleep(10)
os.environ.update(
    SSH_CONNECTION="test", DATABRICKS_REMOTE_ENV="1", DATABRICKS_TOKEN="fake-token",
    DATABRICKS_VIRTUAL_ENV=sys.executable,
    PYTHONPATH=os.environ["TEST_SSH_FIXTURES"], TMPDIR=str(audit.parent),
)
worker = subprocess.Popen(
    ["/bin/sh", "-c", args[-1]], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
)
record(worker=worker.pid)

def forward_requests():
    pending = b""
    try:
        while chunk := os.read(0, 65536):
            pending += chunk
            while b"\n" in pending:
                line, pending = pending.split(b"\n", 1)
                frame = json.loads(line)
                record(sent=frame["kind"], id=frame["id"])
                if os.environ.get("TEST_BAD_SYNC") == "1" and frame["kind"] == "sync":
                    frame["digest"] = "incorrect"
                    line = json.dumps(frame).encode()
                worker.stdin.write(line + b"\n")
                worker.stdin.flush()
                if stall == "execute_write" and frame["kind"] == "sync":
                    time.sleep(10)
    except BrokenPipeError:
        pass
    finally:
        worker.stdin.close()

if stall != "sync_write":
    Thread(target=forward_requests, daemon=True).start()
for line in worker.stdout:
    frame = json.loads(line.split(b":", 2)[2])
    record(received=frame["kind"], id=frame["id"])
    if (stall, frame["kind"]) in {("sync_read", "synced"), ("execute_read", "result")}:
        if keep_pipe_open:
            time.sleep(15)
        continue
    sys.stdout.buffer.write(line)
    sys.stdout.buffer.flush()
sys.exit(worker.wait())
"""

FAKE_SDK = """
import os

class CurrentUser:
    def me(self):
        return type("User", (), {
            "id": os.environ.get("TEST_REMOTE_PRINCIPAL", "12345"),
            "active": True,
        })()

class WorkspaceClient:
    def __init__(self, config):
        assert config.host == "https://example.test"
        self.current_user = CurrentUser()
"""

FAKE_CONFIG = """
class Config:
    cluster_id = None

    def __init__(self, host, auth_type, serverless_compute_id):
        assert (auth_type, serverless_compute_id) == ("pat", "auto")
        self.host = host
"""

FAKE_SPARK = r"""
import json
import os
from pathlib import Path

class Builder:
    def sdkConfig(self, config):
        assert config.host == "https://example.test"
        return self

    def getOrCreate(self):
        return self

    def probe(self):
        return os.getpid(), 15

    def stop(self):
        with Path(os.environ["TEST_SSH_AUDIT"]).open("a") as log:
            record = {"spark_stopped": os.getpid(), "workdir": os.getcwd()}
            log.write(json.dumps(record) + "\n")

class DatabricksSession:
    builder = Builder()
"""


@dataclass
class Project:
    root: Path
    audit: Path
    env: dict[str, str]

    def events(self) -> list[dict[str, Any]]:
        if not self.audit.exists():
            return []
        return [json.loads(line) for line in self.audit.read_text().splitlines()]


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Project:
    fake_bin = tmp_path / "databricks"
    fake_bin.write_text(f"#!{sys.executable}\n{FAKE_CLI}")
    fake_bin.chmod(0o700)
    fixtures = tmp_path / "fixtures"
    for name, text in {
        "databricks/__init__.py": "",
        "databricks/sdk/__init__.py": FAKE_SDK,
        "databricks/sdk/core.py": FAKE_CONFIG,
        "databricks/connect.py": FAKE_SPARK,
    }.items():
        path = fixtures / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    root = tmp_path / "project"
    root.mkdir()
    prefix = tmp_path / "prefix"
    (prefix / "share/jupyter").mkdir(parents=True)
    monkeypatch.setenv("JUPYTER_PATH", str(prefix / "share/jupyter"))
    source = tmp_path / "databrickscfg"
    source.write_text(
        "[__settings__]\nauth_storage = secure\n"
        "[fake-profile]\nhost = https://example.test/\nauth_type = databricks-cli\n"
        "[ambient-profile]\nhost = https://example.invalid/\ntoken = ambient-secret\n"
    )
    audit = tmp_path / "cli.log"
    settings = {
        "PATH": str(tmp_path) + os.pathsep + os.environ.get("PATH", os.defpath),
        "XDG_CONFIG_HOME": str(root / "user-config"),
        "DATABRICKS_CONFIG_FILE": str(source),
        "DATABRICKS_CONFIG_PROFILE": "ambient-profile",
        "DATABRICKS_HOST": "https://example.invalid",
        "DATABRICKS_TOKEN": "ambient-secret",
        "DATABRICKS_BUNDLE_ENV": "ambient-target",
        "TEST_SSH_AUDIT": str(audit),
        "TEST_SSH_FIXTURES": str(fixtures),
    }
    install_kernel(prefix=str(prefix))
    with monkeypatch.context() as install:
        for key, value in settings.items():
            install.setenv(key, value)
        install.delenv("DATABRICKS_AUTH_STORAGE", raising=False)
        install.setattr(sys.stdin, "isatty", lambda: True)
        install.setattr("builtins.input", lambda _: "yes")
        install.setattr(
            sys,
            "argv",
            [
                "install",
                "--prefix",
                str(prefix),
                "--serverless-ssh",
                "--profile",
                "fake-profile",
            ],
        )
        install_main()
        app_binding = binding_path()
        assert app_binding.stat().st_mode & 0o777 == 0o600
        assert json.loads(app_binding.read_text()) == {
            "schema": 1,
            "profile": "fake-profile",
            "host": "https://example.test",
            "principal": "12345",
        }
    classic = prefix / "share/jupyter/kernels/databricks/kernel.json"
    assert "env" not in json.loads(classic.read_text())
    serverless = prefix / "share/jupyter/kernels/databricks-serverless-ssh/kernel.json"
    spec = json.loads(serverless.read_text())
    assert spec["display_name"] == "Databricks Serverless SSH"
    assert spec["env"] == {"JUPYTER_DATABRICKS_KERNEL_BACKEND": "serverless-ssh"}
    env = {**os.environ, **settings}
    env["DATABRICKS_AUTH_STORAGE"] = "secure"
    return Project(root, audit, env)


def test_workspace_profile_routing_ids_are_not_projected(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key, value in project.env.items():
        if key.startswith("DATABRICKS_") or key == "PATH":
            monkeypatch.setenv(key, value)
    monkeypatch.setenv("DATABRICKS_ACCOUNT_ID", "ambient-account")
    monkeypatch.setenv("DATABRICKS_WORKSPACE_ID", "67890")
    source = Path(project.env["DATABRICKS_CONFIG_FILE"])
    routing_ids = "account_id = fixture-account\nworkspace_id = 12345\n"
    profile = "[fake-profile]\nauth_type = databricks-cli\n" + routing_ids
    workspace = "https://dbc-12345678-abcd.cloud.databricks.com"
    monkeypatch.setenv("TEST_WORKSPACE_HOST", workspace)
    source.write_text(profile + f"host = {workspace}\n")
    launch = CLILaunch("fake-profile", expected_host=workspace)
    try:
        projection = Path(launch.env["DATABRICKS_CONFIG_FILE"])
        assert projection != source
        assert projection.read_text().splitlines() == [
            "[fake-profile]",
            f"host = {workspace}",
            "auth_type = databricks-cli",
            "",
        ]
        assert launch.identity()[0] == "12345"
    finally:
        launch.close()
    assert not projection.exists()

    for host, credential in (
        ("https://accounts.cloud.databricks.com", ""),
        ("https://accounts-dod.cloud.databricks.mil", ""),
        ("https://acme.databricks.com", ""),
        ("https://oregon.cloud.databricks.com", ""),
        (f"{workspace}.example.test", ""),
        (workspace, "token = fixture-token\n"),
    ):
        source.write_text(profile + f"host = {host}\n" + credential)
        with pytest.raises(
            PoCError, match="existing direct workspace CLI OAuth profile"
        ):
            CLILaunch("fake-profile", expected_host=host).close()

    dod_account = "https://accounts-dod.cloud.databricks.mil"
    source.write_text(f"[fake-profile]\nhost = {dod_account}\n")
    with pytest.raises(PoCError, match="existing direct workspace CLI OAuth profile"):
        CLILaunch("fake-profile", expected_host=dod_account).close()


def _notebook(project: Project, *sources: str, **options: Any) -> Any:
    book = nbformat.v4.new_notebook(
        cells=[nbformat.v4.new_code_cell(source) for source in sources],
    )
    NotebookClient(
        book,
        kernel_name="databricks-serverless-ssh",
        timeout=30,
        allow_errors=True,
        **options,
    ).execute(cwd=str(project.root), env=project.env)
    return book.cells


def _wait_for_event(project: Project, expected: dict[str, Any]) -> None:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if expected in project.events():
            return
        time.sleep(0.02)
    raise AssertionError(f"Missing fake SSH event: {expected}")


def test_installed_serverless_kernel(project: Project) -> None:
    module = project.root / "src" / "demo_fixture.py"

    def edit_files(*, cell: Any, cell_index: int) -> None:
        if cell_index == 1:
            module.parent.mkdir()
            module.write_text("VALUE = 1\n")
        elif cell_index == 2:
            module.write_text("VALUE = 2\n")
        elif cell_index == 4:
            module.unlink()

    cells = _notebook(
        project,
        "import os\nfrom pathlib import Path\n"
        "assert not Path('user-config/jupyter-databricks-kernel/'"
        "'serverless-ssh.json').exists()\n"
        "worker_pid = os.getpid()\nx = 41\nprint('started')",
        "assert Path('src/demo_fixture.py').read_text() == 'VALUE = 1\\n'\n"
        "import demo_fixture\nassert os.getpid() == worker_pid == spark.probe()[0]\n"
        "assert demo_fixture.VALUE == 1\nprint('second')\nx + 1",
        "assert Path('src/demo_fixture.py').read_text() == 'VALUE = 2\\n'\n"
        "assert demo_fixture.VALUE == 1\n"
        "import importlib\nimportlib.reload(demo_fixture).VALUE",
        "raise ValueError('synthetic error')",
        "assert not Path('src/demo_fixture.py').exists()\nx + spark.probe()[1]",
        on_cell_execute=edit_files,
    )
    events = project.events()
    assert len([event for event in events if "cli" in event]) == 1
    assert len([event for event in events if "worker" in event]) == 1
    assert [event.get("received") or event.get("sent") for event in events[3:-1]] == (
        ["sync", "synced", "execute", "result"] * len(cells)
    )
    assert events[-1]["spark_stopped"] == events[1]["worker"]
    assert not Path(events[-1]["workdir"]).exists()
    assert cells[0].outputs[0].text == "started\n"
    assert cells[1].outputs[0].text == "second\n"
    assert cells[1].outputs[1].data["text/plain"] == "42"
    assert cells[2].outputs[0].data["text/plain"] == "2"
    assert cells[3].outputs[0].ename == "ValueError"
    assert cells[3].outputs[0].evalue == "synthetic error"
    assert cells[4].outputs[0].data["text/plain"] == "56"


def _shell_reply(
    client: BlockingKernelClient, request: str, msg_type: str, deadline: float
) -> dict[str, Any]:
    while (remaining := deadline - time.monotonic()) > 0:
        reply = client.get_shell_msg(timeout=remaining)
        if (
            reply["parent_header"].get("msg_id") == request
            and reply["msg_type"] == msg_type
        ):
            return reply
    raise AssertionError(f"Timed out waiting for {msg_type} for request {request}")


def _cell_iopub(client: BlockingKernelClient, request: str) -> list[dict[str, Any]]:
    events = []
    deadline = time.monotonic() + 15
    while (remaining := deadline - time.monotonic()) > 0:
        message = client.get_iopub_msg(timeout=remaining)
        if message["parent_header"].get("msg_id") != request:
            continue
        events.append(message)
        if (
            message["msg_type"] == "status"
            and message["content"]["execution_state"] == "idle"
        ):
            return events
    raise AssertionError("Missing matching IOPub idle")


def test_serverless_progress_is_ephemeral_and_silent_is_quiet(project: Project) -> None:
    manager = KernelManager(kernel_name="databricks-serverless-ssh")
    manager.start_kernel(cwd=str(project.root), env=project.env)
    client = manager.client()
    client.start_channels()
    try:
        client.wait_for_ready(timeout=15)
        request = client.execute(
            "import sys, time\n"
            "print('out')\n"
            "print('err', file=sys.stderr)\n"
            "time.sleep(1.2)\n"
            "42"
        )
        messages = _cell_iopub(client, request)
        reply = _shell_reply(client, request, "execute_reply", time.monotonic() + 5)
        assert reply["content"]["status"] == "ok"
        kinds = [message["msg_type"] for message in messages]
        assert kinds[:3] == ["status", "execute_input", "display_data"]
        assert kinds[-5:] == [
            "clear_output",
            "stream",
            "stream",
            "execute_result",
            "status",
        ]
        progress = messages[2:-5]
        assert all(
            message["msg_type"] == "update_display_data" for message in progress[1:]
        )
        assert len({m["content"]["transient"]["display_id"] for m in progress}) == 1
        texts = [m["content"]["data"]["text/plain"] for m in progress]
        phases = [text.split(" ", 1)[1].rsplit(" | ", 1)[0] for text in texts]
        assert list(dict.fromkeys(phases)) == [
            "Connecting to Serverless",
            "Synchronizing files",
            "Executing cell",
        ]
        first_execution = phases.index("Executing cell")
        assert phases.count("Executing cell") >= 2
        elapsed = [float(text.rsplit(" | ", 1)[1][:-1]) for text in texts]
        assert elapsed == sorted(elapsed)
        assert elapsed[-1] - elapsed[first_execution] >= 0.4
        assert [m["content"] for m in messages[-4:-2]] == [
            {"name": "stdout", "text": "out\n"},
            {"name": "stderr", "text": "err\n"},
        ]
        assert messages[-2]["content"]["data"] == {"text/plain": "42"}

        silent = client.execute("raise ValueError('quiet')", silent=True)
        assert [m["msg_type"] for m in _cell_iopub(client, silent)] == [
            "status",
            "status",
        ]
        silent_reply = _shell_reply(
            client, silent, "execute_reply", time.monotonic() + 5
        )
        assert silent_reply["content"]["ename"] == "ValueError"
        assert silent_reply["content"]["evalue"] == "quiet"

        failure = client.execute("raise ValueError('failure')")
        failure_messages = _cell_iopub(client, failure)
        assert [m["msg_type"] for m in failure_messages[-3:]] == [
            "clear_output",
            "error",
            "status",
        ]
        fail_reply = _shell_reply(
            client, failure, "execute_reply", time.monotonic() + 5
        )
        assert fail_reply["content"]["ename"] == "ValueError"
        assert failure_messages[-2]["content"]["evalue"] == "failure"
        assert (
            failure_messages[2]["content"]["transient"]["display_id"]
            != progress[0]["content"]["transient"]["display_id"]
        )
    finally:
        manager.shutdown_kernel(now=False)
        client.stop_channels()


def test_profile_bound_kernel_two_distinct_requests(project: Project) -> None:
    nested = project.root / "src" / "candidate" / "metrics.py"
    nested.parent.mkdir(parents=True)
    nested.write_text("VALUE = 42\n")

    def execute(client: BlockingKernelClient, code: str) -> str:
        request = client.execute(code)
        deadline = time.monotonic() + 20
        reply = _shell_reply(client, request, "execute_reply", deadline)
        assert reply["content"]["status"] == "ok"
        result = None
        while True:
            msg = client.get_iopub_msg(timeout=max(0, deadline - time.monotonic()))
            if msg["parent_header"].get("msg_id") != request:
                continue
            if msg["msg_type"] == "execute_result":
                result = msg["content"]["data"]["text/plain"]
            if (
                msg["msg_type"] == "status"
                and msg["content"]["execution_state"] == "idle"
            ):
                break
        assert result is not None
        return result

    names = []
    for _ in range(2):
        prior_events = len(project.events())
        manager = KernelManager(kernel_name="databricks-serverless-ssh")
        manager.start_kernel(cwd=str(project.root), env=project.env)
        client = manager.client()
        client.start_channels()
        try:
            client.wait_for_ready(timeout=30)
            assert len(project.events()) == prior_events
            # Leave an earlier reply queued, as readiness can do on CI.
            client.kernel_info()
            request = client.kernel_info()
            reply = _shell_reply(
                client, request, "kernel_info_reply", time.monotonic() + 20
            )
            expected_name = serverless_ssh._connection_name(reply["header"]["session"])
            assert (
                execute(
                    client,
                    "import os\nfrom pathlib import Path\n"
                    "from candidate import metrics\nworker = os.getpid()\n"
                    "assert Path(metrics.__file__).relative_to(Path.cwd()).as_posix() "
                    "== 'src/candidate/metrics.py'\n"
                    "assert Path(metrics.__file__).read_bytes() == b'VALUE = 42\\n'\n"
                    "first = metrics.VALUE\nfirst",
                )
                == "42"
            )
            assert (
                execute(
                    client,
                    "assert os.getpid() == worker == spark.probe()[0]\n"
                    "first + spark.probe()[1]",
                )
                == "57"
            )
        finally:
            manager.shutdown_kernel(now=False)
            client.stop_channels()
        events = project.events()[prior_events:]
        assert [event["connection_name"] for event in events if "cli" in event] == [
            expected_name
        ]
        names.append(expected_name)
        assert [event["id"] for event in events if event.get("sent") == "execute"] == [
            2,
            4,
        ]
        assert len([event for event in events if "worker" in event]) == 1
        assert events[-1]["spark_stopped"] == events[1]["worker"]
        assert not Path(events[-1]["workdir"]).exists()
    assert len(set(names)) == 2


@pytest.mark.parametrize(
    ("setting", "value", "starts_cli"),
    [
        ("TEST_AUTH_STATUS", "error", False),
        ("TEST_CLI_PRINCIPAL", "67890", False),
        ("TEST_REMOTE_PRINCIPAL", "67890", True),
    ],
)
def test_fresh_identity_gate_blocks_project_data(
    project: Project, setting: str, value: str, starts_cli: bool
) -> None:
    project.env[setting] = value
    (project.root / "synthetic.txt").write_text("sample")
    cell = _notebook(project, "raise AssertionError('must not dispatch')")[0]
    assert cell.outputs[0].ename == "PoCError"
    events = project.events()
    assert any("cli" in event for event in events) is starts_cli
    assert not any("sent" in event for event in events)


def test_bad_sync_blocks_cell_before_dispatch(project: Project) -> None:
    project.env["TEST_BAD_SYNC"] = "1"
    cells = _notebook(project, "raise AssertionError('should never dispatch')")
    assert cells[0].outputs[0].ename == "PoCError"
    assert "before cell dispatch" in cells[0].outputs[0].evalue
    assert [event["sent"] for event in project.events() if "sent" in event] == ["sync"]


def test_disconnect_after_dispatch_is_unknown_and_not_replayed(
    project: Project,
) -> None:
    cells = _notebook(project, "import os\n1", "os._exit(0)", "3")
    assert cells[0].outputs[0].data["text/plain"] == "1"
    assert cells[1].outputs[0].ename == "UnknownExecution"
    assert "UNKNOWN after dispatch" in cells[1].outputs[0].evalue
    assert "Previous cell outcome is UNKNOWN" in cells[2].outputs[0].evalue
    events = project.events()
    assert len([event for event in events if "cli" in event]) == 1
    assert [event["sent"] for event in events if "sent" in event] == [
        "sync",
        "execute",
        "sync",
        "execute",
    ]


def test_message_interrupt_restart_and_shutdown(project: Project) -> None:
    manager = KernelManager(kernel_name="databricks-serverless-ssh")
    manager.start_kernel(cwd=str(project.root), env=project.env)
    client = manager.client()
    client.start_channels()
    try:
        client.wait_for_ready(timeout=30)
        request = client.execute("import time\nx = 98\ntime.sleep(60)")
        _wait_for_event(project, {"sent": "execute", "id": 2})
        manager.interrupt_kernel()
        interrupted = _shell_reply(
            client, request, "execute_reply", time.monotonic() + 15
        )["content"]
        assert interrupted["ename"] == "UnknownExecution"
        interrupted_iopub = _cell_iopub(client, request)
        assert [m["msg_type"] for m in interrupted_iopub[-3:]] == [
            "clear_output",
            "error",
            "status",
        ]
        assert interrupted_iopub[-2]["content"]["ename"] == "UnknownExecution"

        original_worker = next(
            event["worker"] for event in project.events() if "worker" in event
        )
        deadline = time.monotonic() + 10
        while True:
            stopped = next(
                (
                    event
                    for event in project.events()
                    if event.get("spark_stopped") == original_worker
                ),
                None,
            )
            if stopped is not None and not Path(stopped["workdir"]).exists():
                break
            if time.monotonic() >= deadline:
                raise AssertionError(
                    "Interrupted worker did not clean up its own project"
                )
            time.sleep(0.02)

        manager.restart_kernel(now=False)
        client.wait_for_ready(timeout=30)
        request = client.execute("assert 'x' not in globals()\nspark.probe()[1]")
        reply = _shell_reply(client, request, "execute_reply", time.monotonic() + 15)
        assert reply["content"]["status"] == "ok"
    finally:
        manager.shutdown_kernel(now=False)
        client.stop_channels()
    events = project.events()
    assert len([event for event in events if "cli" in event]) == 2
    workers = [event["worker"] for event in events if "worker" in event]
    assert len(set(workers)) == 2
    assert events[-1]["spark_stopped"] == workers[-1]
    assert not Path(events[-1]["workdir"]).exists()


@pytest.mark.parametrize(
    ("phase", "kind", "error", "sends"),
    [
        ("sync_read", "synced", "PoCError", ["sync"]),
        ("execute_read", "result", "UnknownExecution", ["sync", "execute"]),
    ],
)
def test_interrupt_completes_with_open_transport_pipe(
    project: Project, phase: str, kind: str, error: str, sends: list[str]
) -> None:
    project.env.update(TEST_STALL_TRANSPORT=phase, TEST_KEEP_TRANSPORT_OPEN="1")
    manager = KernelManager(kernel_name="databricks-serverless-ssh")
    manager.start_kernel(cwd=str(project.root), env=project.env)
    client = manager.client()
    client.start_channels()
    try:
        client.wait_for_ready(timeout=30)
        request = client.execute("x = 98")
        _wait_for_event(project, {"received": kind, "id": len(sends)})
        cli_pid = next(event["cli"] for event in project.events() if "cli" in event)
        manager.interrupt_kernel()
        reply = _shell_reply(client, request, "execute_reply", time.monotonic() + 3)
        assert reply["content"]["ename"] == error
        os.kill(cli_pid, 0)
        request = client.execute("raise AssertionError('must not dispatch')")
        reply = _shell_reply(client, request, "execute_reply", time.monotonic() + 3)
        assert reply["content"]["ename"] == error
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            try:
                os.kill(cli_pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.02)
        else:
            raise AssertionError("Interrupted CLI process did not stop")
    finally:
        manager.shutdown_kernel(now=False)
        client.stop_channels()
    assert [event["sent"] for event in project.events() if "sent" in event] == sends


def test_oversized_result_and_error_stay_definite(project: Project) -> None:
    cells = _notebook(
        project,
        "import sys\n"
        "noisy = chr(0) * 600_000\n"
        "print(noisy); print(noisy, file=sys.stderr)\n"
        "('😀' + chr(92) + chr(34)) * 900_000",
        "print(noisy); print(noisy, file=sys.stderr)\n"
        "raise ValueError(('😀' + chr(92) + chr(34)) * 900_000)",
        "21 * 2",
    )
    marker = "[Serverless SSH result truncated]"
    assert [output.name for output in cells[0].outputs[:2]] == ["stdout", "stderr"]
    assert all(marker in output.text for output in cells[0].outputs[:2])
    assert marker in cells[0].outputs[2].data["text/plain"]
    assert [output.name for output in cells[1].outputs[:2]] == ["stdout", "stderr"]
    error = cells[1].outputs[2]
    assert error.ename == "ValueError"
    assert marker in error.evalue
    assert any(marker in line for line in error.traceback)
    assert cells[2].outputs[0].data["text/plain"] == "42"
    assert len([event for event in project.events() if "worker" in event]) == 1


def test_child_stdio_and_project_context(project: Project) -> None:
    (project.root / "src").mkdir()
    (project.root / "src" / "context_fixture.py").write_text("VALUE = 18\n")
    child = (
        "import sys; assert not sys.stdin.buffer.read(); "
        "sys.stdout.write('child-out'); sys.stderr.write('child-err')"
    )
    cells = _notebook(
        project,
        "import os, subprocess, sys\n"
        "from pathlib import Path\n"
        "root = Path.cwd()\n"
        "import context_fixture\n"
        f"subprocess.run([sys.executable, '-c', {child!r}], check=True)\n"
        "os.chdir(root.parent)\n"
        "sys.path = []\n"
        "context_fixture.VALUE",
        "assert Path.cwd() == root\n"
        "assert str(root / 'src') in sys.path\n"
        "assert Path('src/context_fixture.py').read_bytes() == b'VALUE = 18\\n'\n"
        "assert Path(context_fixture.__file__).resolve() == "
        "root / 'src/context_fixture.py'\n"
        "context_fixture.VALUE",
    )
    assert cells[0].outputs[0].text == "child-out"
    assert cells[0].outputs[1].text == "child-err"
    assert cells[0].outputs[2].data["text/plain"] == "18"
    assert cells[1].outputs[0].data["text/plain"] == "18"


def test_missing_project_root_stops_before_dispatch(project: Project) -> None:
    cells = _notebook(
        project,
        "from pathlib import Path\n"
        "root = Path.cwd()\n"
        "root.rename(root.with_name('moved'))",
        "raise AssertionError('must not dispatch')",
    )
    assert cells[1].outputs[0].ename == "PoCError"
    frames = [event["sent"] for event in project.events() if "sent" in event]
    assert frames == ["sync", "execute", "sync"]


def _transport(
    project: Project,
    monkeypatch: pytest.MonkeyPatch,
) -> serverless_ssh.ServerlessSSHExecutor:
    for key, value in project.env.items():
        monkeypatch.setenv(key, value)
    return serverless_ssh.ServerlessSSHExecutor(
        Config(sync=SyncConfig(source=str(project.root))), "test"
    )


def test_interrupt_before_owner_loop_observes_admission(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = _transport(project, monkeypatch)
    permit_loop = Event()
    run_loop = transport._run_loop

    def delayed_loop(loop: asyncio.AbstractEventLoop) -> None:
        permit_loop.wait(timeout=10)
        run_loop(loop)

    monkeypatch.setattr(transport, "_run_loop", delayed_loop)

    async def run() -> None:
        submitted = asyncio.create_task(transport.execute("raise AssertionError"))
        try:
            await asyncio.sleep(0)
            transport.interrupt()
            with pytest.raises(PoCError, match="interrupted before dispatch"):
                await asyncio.wait_for(submitted, 3)
            assert project.events() == []
            permit_loop.set()
            assert (await transport.execute("21 * 2"))["value"] == "42"
        finally:
            permit_loop.set()
            await asyncio.wait_for(transport.close(), 8)

    asyncio.run(run())
    assert [event["sent"] for event in project.events() if "sent" in event] == [
        "sync",
        "execute",
    ]


@pytest.mark.parametrize(
    ("phase", "kind", "error", "sends"),
    [
        ("sync_read", "synced", PoCError, ["sync"]),
        ("execute_read", "result", UnknownExecution, ["sync", "execute"]),
    ],
)
def test_shutdown_wakes_active_exchange(
    project: Project,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
    kind: str,
    error: type[Exception],
    sends: list[str],
) -> None:
    project.env.update(TEST_STALL_TRANSPORT=phase, TEST_KEEP_TRANSPORT_OPEN="1")
    transport = _transport(project, monkeypatch)

    async def run() -> None:
        cell = asyncio.create_task(transport.execute("42"))
        await asyncio.to_thread(
            _wait_for_event, project, {"received": kind, "id": len(sends)}
        )
        cleanup = asyncio.create_task(transport.close())
        try:
            with pytest.raises(error) as stopped:
                await asyncio.wait_for(cell, 3)
            assert type(stopped.value) is error
            assert not cleanup.done()
        finally:
            await asyncio.wait_for(cleanup, 8)

    asyncio.run(run())
    assert [event["sent"] for event in project.events() if "sent" in event] == sends


def test_matching_reply_wins_interrupt_before_bookkeeping(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = _transport(project, monkeypatch)
    receive = transport._receive

    async def interrupt_at_reply(request_id: int) -> dict[str, Any]:
        reply = await receive(request_id)
        if reply.get("kind") == "result":
            transport.interrupt()
        return reply

    monkeypatch.setattr(transport, "_receive", interrupt_at_reply)

    async def run() -> None:
        try:
            assert (await transport.execute("6 * 7"))["value"] == "42"
            failed = await transport.execute("raise ValueError('definite')")
            assert failed["error"]["ename"] == "ValueError"
            assert failed["error"]["evalue"] == "definite"
            assert (await transport.execute("40 + 3"))["value"] == "43"
        finally:
            await asyncio.wait_for(transport.close(), 8)

    asyncio.run(run())
    assert len([event for event in project.events() if "worker" in event]) == 1
    assert [event["sent"] for event in project.events() if "sent" in event] == [
        "sync",
        "execute",
        "sync",
        "execute",
        "sync",
        "execute",
    ]


@pytest.mark.parametrize("stop", ["interrupt", "close"])
def test_recorded_stop_fences_ssh_spawn(
    project: Project, monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    transport = _transport(project, monkeypatch)
    command = transport._command
    stop_admission = transport._stop_admission
    recorded = Event()

    def mark_stop(*args: Any) -> None:
        stop_admission(*args)
        recorded.set()

    monkeypatch.setattr(transport, "_stop_admission", mark_stop)

    async def run() -> None:
        caller = asyncio.get_running_loop()

        def race_command(*args: Any) -> list[str]:
            argv = command(*args)
            if stop == "interrupt":
                transport.interrupt()
            else:
                asyncio.run_coroutine_threadsafe(transport.close(), caller)
            assert recorded.wait(timeout=3)
            # Return without suspending the owner so its continuation beats the
            # separately queued cancellation callback.
            return argv

        monkeypatch.setattr(transport, "_command", race_command)
        try:
            with pytest.raises(PoCError, match="before dispatch") as stopped:
                await asyncio.wait_for(transport.execute("42"), 6)
            assert type(stopped.value) is PoCError
        finally:
            await asyncio.wait_for(transport.close(), 8)

    asyncio.run(run())
    assert project.events() == []


@pytest.mark.parametrize("stop", ["interrupt", "close"])
def test_stop_owns_blocked_identity_child_until_projection_cleanup(
    project: Project, monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    project.env["TEST_BLOCK_IDENTITY"] = "1"
    transport = _transport(project, monkeypatch)
    monkeypatch.setattr(serverless_ssh, "CLOSE_TIMEOUT", 0.75)

    def wait_for_child() -> dict[str, Any]:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            for event in project.events():
                if event.get("identity") == "blocked":
                    return event
            time.sleep(0.02)
        raise AssertionError("Identity child did not block")

    async def run() -> dict[str, Any]:
        cell = asyncio.create_task(transport.execute("42"))
        cleanup = None
        try:
            child = await asyncio.to_thread(wait_for_child)
            assert Path(child["config"]).is_file()
            if stop == "interrupt":
                transport.interrupt()
            else:
                cleanup = asyncio.create_task(transport.close())
            with pytest.raises(PoCError, match="before dispatch") as stopped:
                await asyncio.wait_for(cell, 3)
            assert type(stopped.value) is PoCError
        finally:
            if cleanup is None:
                await asyncio.wait_for(transport.close(), 4)
            else:
                await asyncio.wait_for(cleanup, 4)
            await asyncio.gather(cell, return_exceptions=True)
        return child

    child = asyncio.run(run())
    assert not Path(child["config"]).parent.exists()
    with pytest.raises(ProcessLookupError):
        os.kill(child["pid"], 0)
    assert project.events() == [
        child,
        {"identity": "stopping", "projection": True},
        {"identity": "exiting", "projection": True},
    ]


def test_close_retains_projection_until_late_ssh_handle_is_owned(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    project.env["TEST_STALL_TRANSPORT"] = "startup"
    transport = _transport(project, monkeypatch)
    real_spawn = asyncio.BaseEventLoop.subprocess_exec
    handle_waiting = Event()
    publish_handle = Event()
    handles: list[asyncio.SubprocessTransport] = []
    monkeypatch.setattr(serverless_ssh, "CLOSE_TIMEOUT", 0.15)

    async def delay_handle(
        loop: asyncio.BaseEventLoop, *args: Any, **kwargs: Any
    ) -> Any:
        pair = await real_spawn(loop, *args, **kwargs)
        if "--server-timeout" in args:
            handles.append(pair[0])
            handle_waiting.set()
            assert await asyncio.to_thread(publish_handle.wait, 8)
        return pair

    monkeypatch.setattr(asyncio.BaseEventLoop, "subprocess_exec", delay_handle)

    async def run() -> None:
        cell = asyncio.create_task(transport.execute("42"))
        try:
            assert await asyncio.to_thread(handle_waiting.wait, 6)
            _worker_transport = handles[0]
            assert _worker_transport.get_returncode() is None
            assert transport._launch is not None
            projection = Path(transport._launch.cwd)
            await asyncio.wait_for(transport.close(), 3)
            assert projection.is_dir()
            assert transport._process is None
            with pytest.raises(PoCError, match="before dispatch"):
                await asyncio.wait_for(cell, 2)
            publish_handle.set()
            thread = transport._thread
            assert thread is not None
            await asyncio.to_thread(thread.join, 5)
            assert not thread.is_alive()
            assert _worker_transport.get_returncode() is not None
            assert not projection.exists()
        finally:
            publish_handle.set()
            await asyncio.wait_for(transport.close(), 4)
            await asyncio.gather(cell, return_exceptions=True)

    asyncio.run(run())
    events = project.events()
    assert len([event for event in events if "cli" in event]) == 1
    assert not any("sent" in event for event in events)


def test_close_retains_projection_while_owned_exit_is_unknown(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = _transport(project, monkeypatch)
    monkeypatch.setattr(serverless_ssh, "CLOSE_TIMEOUT", 0.05)
    ready = Event()
    exited = asyncio.Event()
    signals = []

    class HeldProcess:
        stdin = None
        returncode: int | None = None

        async def wait(self) -> int:
            await exited.wait()
            self.returncode = 0
            return self.returncode

    process = HeldProcess()

    async def block_with_process(*_: Any) -> dict[str, Any]:
        transport._launch = CLILaunch("fake-profile")
        transport._process = process
        transport._ssh_spawn_admitted = True
        ready.set()
        await asyncio.Future()
        raise AssertionError("Cell must be stopped")

    monkeypatch.setattr(transport, "_exchange", block_with_process)
    monkeypatch.setattr(transport, "_signal", signals.append)

    async def run() -> None:
        cell = asyncio.create_task(transport.execute("42"))
        try:
            assert await asyncio.to_thread(ready.wait, 6)
            assert transport._launch is not None
            projection = Path(transport._launch.cwd)
            await asyncio.wait_for(transport.close(), 2)
            assert process.returncode is None
            assert projection.is_dir()
            assert len(signals) == 3
            with pytest.raises(PoCError, match="before dispatch"):
                await asyncio.wait_for(cell, 2)
            assert transport._loop is not None
            transport._loop.call_soon_threadsafe(exited.set)
            thread = transport._thread
            assert thread is not None
            await asyncio.to_thread(thread.join, 4)
            assert not thread.is_alive()
            assert process.returncode == 0
            assert not projection.exists()
        finally:
            if transport._loop is not None and not transport._loop.is_closed():
                transport._loop.call_soon_threadsafe(exited.set)
            await asyncio.wait_for(transport.close(), 4)
            await asyncio.gather(cell, return_exceptions=True)

    asyncio.run(run())
    assert project.events() == []


def test_normal_close_confirms_exit_and_releases_projection(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = _transport(project, monkeypatch)

    async def run() -> None:
        try:
            assert (await transport.execute("6 * 7"))["value"] == "42"
            assert transport._launch is not None
            projection = Path(transport._launch.cwd)
            process = transport._process
            assert process is not None and process.returncode is None
            assert projection.is_dir()
        finally:
            await asyncio.wait_for(transport.close(), 8)
        assert process.returncode is not None
        assert not projection.exists()

    asyncio.run(run())
    assert [event["sent"] for event in project.events() if "sent" in event] == [
        "sync",
        "execute",
    ]


@pytest.mark.parametrize(
    ("phase", "error", "sends"),
    [
        ("startup", PoCError, []),
        ("sync_write", PoCError, []),
        ("sync_read", PoCError, ["sync"]),
        ("execute_write", UnknownExecution, ["sync"]),
        ("execute_read", UnknownExecution, ["sync", "execute"]),
    ],
)
def test_transport_deadlines(
    project: Project,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
    error: type[Exception],
    sends: list[str],
) -> None:
    project.env["TEST_STALL_TRANSPORT"] = phase
    (project.root / "payload.txt").write_text("x" * 512_000)
    transport = _transport(project, monkeypatch)
    monkeypatch.setattr(
        serverless_ssh, "START_TIMEOUT", 0.25 if phase == "startup" else 3
    )
    monkeypatch.setattr(serverless_ssh, "SYNC_TIMEOUT", 0.35)
    monkeypatch.setattr(serverless_ssh, "CELL_TIMEOUT", 0.35)
    monkeypatch.setattr(serverless_ssh, "CLOSE_TIMEOUT", 0.25)

    async def run() -> None:
        try:
            with pytest.raises(error):
                await asyncio.wait_for(transport.execute("#" + "x" * 512_000), 6)
        finally:
            await asyncio.wait_for(transport.close(), 3)

    asyncio.run(run())
    assert [event["sent"] for event in project.events() if "sent" in event] == sends


def test_distinct_snapshots_are_serial_across_loops(
    project: Project,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sample = project.root / "input.txt"
    sample.write_text("first")
    first_code = (
        "import time\nfrom pathlib import Path\ntime.sleep(0.4)\n"
        "value = Path('input.txt').read_text()\nassert value == 'first'\nvalue"
    )
    second_code = (
        "value = Path('input.txt').read_text()\nassert value == 'second'\nvalue"
    )
    transport = _transport(project, monkeypatch)
    try:
        with ThreadPoolExecutor(max_workers=2) as callers:
            first = callers.submit(lambda: asyncio.run(transport.execute(first_code)))
            _wait_for_event(project, {"sent": "execute", "id": 2})
            sample.write_text("second")
            second = callers.submit(lambda: asyncio.run(transport.execute(second_code)))
            assert first.result(timeout=10)["value"] == "'first'"
            assert second.result(timeout=10)["value"] == "'second'"
    finally:
        asyncio.run(transport.close())
    events = project.events()
    assert len([event for event in events if "worker" in event]) == 1
    assert [event.get("received") or event.get("sent") for event in events[3:-1]] == (
        ["sync", "synced", "execute", "result"] * 2
    )


def test_excluded_venv_symlink_does_not_mask_selected_symlink(project: Project) -> None:
    target = project.root.parent / "local-fixture"
    target.mkdir()
    (target / "synthetic.txt").write_text("fixture")
    (project.root / ".venv").symlink_to(target, target_is_directory=True)

    def add_selected_link(*, cell: Any, cell_index: int) -> None:
        link = project.root / "selected.txt"
        if cell_index == 1:
            link.symlink_to(target / "synthetic.txt")
        elif cell_index == 2:
            link.unlink()

    cells = _notebook(
        project,
        "remembered = 42\nremembered",
        "43",
        "remembered + 2",
        on_cell_execute=add_selected_link,
    )
    assert cells[0].outputs[0].data["text/plain"] == "42"
    assert cells[1].outputs[0].ename == "PoCError"
    assert "Symlink" in cells[1].outputs[0].evalue
    assert cells[2].outputs[0].data["text/plain"] == "44"
    events = project.events()
    assert len([event for event in events if "worker" in event]) == 1
    assert [event["sent"] for event in events if "sent" in event] == [
        "sync",
        "execute",
        "sync",
        "execute",
    ]
