"""Shared synthetic notebook checks for the installed kernels."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import nbformat
from jupyter_client.kernelspec import KernelSpecManager

from tests import classic_jupyter_fixture
from tests.test_serverless_ssh_kernel import Project
from tests.test_serverless_ssh_kernel import project as project

CLASSIC_BOOTSTRAP = """
import ipaddress
import os
import sys
import traceback
from pathlib import Path

if sys.argv[0] == "-m":
    try:
        owned = Path(os.environ["JDK_CLASSIC_TEST_ROOT"]).resolve()

        def check_address(event, args):
            if event in ("socket.connect", "socket.bind", "socket.sendto"):
                address = args[1]
                if isinstance(address, tuple):
                    if not ipaddress.ip_address(address[0]).is_loopback:
                        raise PermissionError("Classic test requires loopback")
                elif (
                    not isinstance(address, str)
                    or not Path(address).is_relative_to(owned)
                ):
                    raise PermissionError("Classic test requires owned sockets")
            elif event in ("socket.getaddrinfo", "socket.gethostbyname"):
                host = args[0]
                if (
                    host not in (None, "localhost")
                    and not ipaddress.ip_address(host).is_loopback
                ):
                    raise PermissionError("Classic test requires loopback DNS")

        sys.addaudithook(check_address)
        Path.home = classmethod(lambda cls: owned / "home")
        from classic_sdk import install
        install()
    except BaseException:
        traceback.print_exc()
        os._exit(78)
"""


def _project_root(root: Path) -> Path:
    root.mkdir(exist_ok=True)
    (root / "pyproject.toml").write_text("# Synthetic notebook project.\n")
    return root


def _classic_env(tmp_path: Path, value: str) -> tuple[dict[str, str], Path]:
    storage = tmp_path / f"classic-storage-{value}"
    storage.mkdir()
    for name in ("home", "config", "data", "runtime", "ipython", "cache"):
        (storage / name).mkdir()
    injection = storage / "injection"
    injection.mkdir()
    shutil.copyfile(classic_jupyter_fixture.__file__, injection / "classic_sdk.py")
    (injection / "sitecustomize.py").write_text(CLASSIC_BOOTSTRAP)
    prefix = tmp_path / "prefix/share/jupyter"
    spec = KernelSpecManager().get_kernel_spec("databricks")
    assert Path(spec.resource_dir).is_relative_to(prefix)
    assert Path(spec.argv[0]) == Path(sys.executable)
    audit = storage / "commands.jsonl"
    config = storage / "databrickscfg"
    config.write_text("[DEFAULT]\n")
    return {
        "PATH": os.pathsep.join((str(Path(sys.executable).parent), os.defpath)),
        "PYTHONPATH": str(injection),
        "PYTHONDONTWRITEBYTECODE": "1",
        "JUPYTER_PATH": str(tmp_path / "prefix/share/jupyter"),
        "JUPYTER_CONFIG_DIR": str(storage / "config"),
        "JUPYTER_DATA_DIR": str(storage / "data"),
        "JUPYTER_RUNTIME_DIR": str(storage / "runtime"),
        "IPYTHONDIR": str(storage / "ipython"),
        "XDG_CACHE_HOME": str(storage / "cache"),
        "DATABRICKS_CLUSTER_ID": "synthetic-classic",
        "DATABRICKS_MCP_PROFILE": "synthetic-classic",
        "DATABRICKS_CONFIG_FILE": str(config),
        "DATABRICKS_CONFIG_PROFILE": "DEFAULT",
        "DATABRICKS_HOST": "http://127.0.0.1:9",
        "DATABRICKS_AUTH_TYPE": "pat",
        "DATABRICKS_TOKEN": "synthetic",
        "JDK_CLASSIC_TEST_ROOT": str(storage),
        "JDK_CLASSIC_TEST_AUDIT": str(audit),
        "JUPYTER_DATABRICKS_KERNEL_BACKEND": "classic",
        "JUPYTER_DATABRICKS_KERNEL_EXTRACT_DIR": str(storage / "extracted"),
    }, audit


def _execute(
    kernel: str, source: Path, output: Path, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    assert not output.exists()
    return subprocess.run(  # noqa: S603
        [
            str(Path(sys.executable).with_name("jupyter")),
            "execute",
            source.name,
            f"--kernel_name={kernel}",
            f"--output=../parity-outputs/{output.stem}",
            "--timeout=30",
            "--startup_timeout=30",
        ],
        cwd=source.parent,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=90,
    )


def _classic_context(audit: Path, dispatches: int) -> str:
    events = [json.loads(line) for line in audit.read_text().splitlines()]
    assert events[0] == {"bootstrap": ["executor", "sync"]}
    assert [e["bound"] for e in events if "bound" in e] == ["executor", "sync"]
    (context,) = (e["context"] for e in events if "context" in e)
    assert [e["dispatched"] for e in events if "dispatched" in e] == [
        context
    ] * dispatches
    destroyed = [e["destroyed"] for e in events if "destroyed" in e]
    if destroyed:
        assert destroyed == [context]
    print(f"Classic context destroy observed: {bool(destroyed)}")
    return context


def test_installed_backends_see_sidecar_edits(project: Project, tmp_path: Path) -> None:
    classic_project = _project_root(tmp_path / "classic-project")
    _project_root(project.root)
    assert Path(
        shutil.which("databricks", path=project.env["PATH"]) or ""
    ).resolve() == project.audit.with_name("databricks")
    notebook = nbformat.v4.new_notebook(
        cells=[
            nbformat.v4.new_code_cell(
                'assert "_parity_state" not in globals()\n'
                "from _parity_values import value as _parity_state\n"
                "print(_parity_state)"
            ),
            nbformat.v4.new_code_cell("print(_parity_state + 10)"),
        ],
    )
    original = nbformat.writes(notebook).encode()
    output_dir = tmp_path / "parity-outputs"
    output_dir.mkdir()
    classic_contexts = []
    for kernel, root in (
        ("databricks", classic_project),
        ("databricks-serverless-ssh", project.root),
    ):
        source = root / "parity.ipynb"
        source.write_bytes(original)
        sidecar = root / "_parity_values.py"
        for value in (42, 43):
            sidecar.write_text(f"value = {value}\n")
            output = output_dir / f"{kernel}-{value}.ipynb"
            before = len(project.events())
            if kernel == "databricks":
                env, audit = _classic_env(tmp_path, str(value))
            else:
                env = project.env
            run = _execute(kernel, source, output, env)
            assert run.returncode == 0, run.stderr
            assert source.read_bytes() == original
            assert sidecar.read_text() == f"value = {value}\n"
            cells = nbformat.read(output, as_version=4).cells
            assert len(cells) == 2
            assert not any(
                item.output_type == "error" for cell in cells for item in cell.outputs
            )
            stdout = [
                "".join(
                    item.text
                    for item in cell.outputs
                    if item.output_type == "stream" and item.name == "stdout"
                )
                for cell in cells
            ]
            assert [text.strip() for text in stdout] == [str(value), str(value + 10)]
            print(f"{kernel}: {value}/{value + 10}; exit={run.returncode}")
            if kernel == "databricks":
                classic_contexts.append(_classic_context(audit, dispatches=2))
            else:
                sent = [e["sent"] for e in project.events()[before:] if "sent" in e]
                assert sent[0] == "sync" and sent.count("execute") == 2
    assert len(set(classic_contexts)) == 2


def test_installed_classic_reports_error_without_export(
    project: Project, tmp_path: Path
) -> None:
    root = _project_root(tmp_path / "classic-project")
    notebook = nbformat.v4.new_notebook(
        cells=[
            nbformat.v4.new_code_cell(
                "from _parity_values import value as _parity_state\n"
                'raise ValueError("synthetic Classic notebook failure")'
            ),
            nbformat.v4.new_code_cell("print(_parity_state + 10)"),
        ],
    )
    source = root / "error.ipynb"
    original = nbformat.writes(notebook).encode()
    source.write_bytes(original)
    (root / "_parity_values.py").write_text("value = 42\n")
    output = tmp_path / "parity-outputs/error.ipynb"
    output.parent.mkdir()
    env, audit = _classic_env(tmp_path, "error")
    run = _execute("databricks", source, output, env)
    assert run.returncode == 1, run.stderr
    assert "CellExecutionError" in run.stderr
    assert "ValueError: synthetic Classic notebook failure" in run.stderr
    assert source.read_bytes() == original and not output.exists()
    _classic_context(audit, dispatches=1)
    print("databricks: synthetic user failure; exit=1, no export, one dispatch")


def test_classic_child_bootstrap_failure_is_fatal(
    project: Project, tmp_path: Path
) -> None:
    env, audit = _classic_env(tmp_path, "bootstrap")
    injection = Path(env["PYTHONPATH"])
    (injection / "classic_sdk.py").write_text(
        'raise RuntimeError("synthetic Classic bootstrap failure")\n'
    )
    spec = KernelSpecManager().get_kernel_spec("databricks")
    run = subprocess.run(  # noqa: S603
        [*spec.argv[:3], "--help"],
        cwd=project.root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert run.returncode == 78, run.stderr
    assert "synthetic Classic bootstrap failure" in run.stderr
    assert not audit.exists()
