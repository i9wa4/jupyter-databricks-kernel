import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from jupyter_databricks_kernel import serverless_profile, serverless_ssh
from jupyter_databricks_kernel.config import Config, SyncConfig


def test_retired_executor_releases_only_its_local_projection(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    projected = tmp_path / "projected"
    projected.mkdir()
    cli = tmp_path / "databricks"
    cli.symlink_to("/usr/bin/false")
    source = tmp_path / "profiles"
    source.write_text(
        "[test]\nhost = https://example.test\nauth_type = databricks-cli\n"
    )
    monkeypatch.delenv("DATABRICKS_AUTH_STORAGE", raising=False)
    monkeypatch.setattr(serverless_profile, "cli_config_path", lambda: source)
    monkeypatch.setattr(
        serverless_profile.shutil,
        "which",
        lambda name: str(cli) if name == "databricks" else None,
    )
    make_temp = serverless_profile.mkdtemp
    monkeypatch.setattr(
        serverless_profile,
        "mkdtemp",
        lambda **kwargs: make_temp(dir=projected, **kwargs),
    )
    config = Config(sync=SyncConfig(source=str(project)))
    retired = serverless_ssh.ServerlessSSHExecutor(config, "retired")
    peer = serverless_ssh.ServerlessSSHExecutor(config, "peer")
    mine = serverless_profile.CLILaunch("test")
    other = serverless_profile.CLILaunch("test")
    retired._launch, peer._launch = mine, other
    mine_path, peer_path = Path(mine.cwd), Path(other.cwd)
    peer_bytes = (peer_path / "profiles").read_bytes()
    assert mine_path != peer_path and mine_path.parent == peer_path.parent == projected
    retired._ssh_spawn_admitted = True
    peer._ssh_spawn_admitted = True

    async def finished():
        return 0

    retired._process = SimpleNamespace(returncode=0, stdin=None, wait=finished)
    active_peer = SimpleNamespace(returncode=None, stdin=None)
    peer._process = active_peer

    async def exercise():
        await retired._close()
        await retired._close()

    try:
        with patch.object(
            serverless_ssh.ServerlessSSHExecutor,
            "_spawn_ssh",
            side_effect=AssertionError("process spawn"),
        ) as spawn:
            asyncio.run(exercise())
            spawn.assert_not_called()
        assert retired._launch is None and not mine_path.exists()
        assert peer._launch is other and peer._process is active_peer
        assert not peer._closed and active_peer.returncode is None
        assert (peer_path / "profiles").read_bytes() == peer_bytes
        assert (peer_path / "databricks").resolve() == cli.resolve()
        assert list(projected.iterdir()) == [peer_path]
    finally:
        for launch in (mine, other):
            if Path(launch.cwd).exists():
                launch.close()
    assert not list(projected.iterdir())
