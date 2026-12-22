"""Bind the opt-in kernel to an existing Databricks CLI workspace login."""

from __future__ import annotations

import configparser
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile, mkdtemp
from typing import Any
from urllib.parse import urlsplit

from .serverless_poc import PoCError

INSTALL_COMMAND = (
    "python -m jupyter_databricks_kernel.install --serverless-ssh --profile NAME"
)
_OAUTH = "databricks-cli"
_AUTH_DEADLINE = 15


@dataclass(frozen=True)
class Binding:
    profile: str
    host: str
    principal: str
    schema: int = 1


def binding_path() -> Path:
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    if not config_home.is_absolute():
        config_home = Path.home() / ".config"
    return config_home / "jupyter-databricks-kernel" / "serverless-ssh.json"


def _valid_name(name: str) -> bool:
    return bool(
        name
        and name != "__settings__"
        and name == name.strip()
        and not set(name) & set("[]\r\n\0")
    )


def _workspace(value: str) -> str:
    if any(char.isspace() for char in value):
        raise ValueError("Invalid workspace URL")
    url = urlsplit(value)
    host = url.hostname or ""
    if (
        url.scheme != "https"
        or not re.fullmatch(r"[a-z0-9][a-z0-9.-]+", host)
        or host.startswith(("accounts.", "accounts-dod."))
        or url.netloc.lower() not in {host, host + ":443"}
        or url.path not in {"", "/"}
        or url.query
        or url.fragment
    ):
        raise ValueError("Invalid workspace URL")
    return "https://" + host


def _private_directory(path: Path) -> None:
    status = path.lstat()
    if (
        not stat.S_ISDIR(status.st_mode)
        or status.st_uid != os.getuid()
        or status.st_mode & 0o077
    ):
        raise ValueError(
            "Serverless preference directory requires owner-only permissions"
        )


def load_binding() -> Binding:
    path = binding_path()
    try:
        _private_directory(path.parent)
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(path, flags), encoding="utf-8") as f:
            status = os.fstat(f.fileno())
            if (
                not stat.S_ISREG(status.st_mode)
                or status.st_uid != os.getuid()
                or status.st_mode & 0o077
                or status.st_size > 4096
            ):
                raise ValueError("Invalid binding file")
            binding = Binding(**json.load(f))
        if (
            type(binding.schema) is not int
            or binding.schema != 1
            or not isinstance(binding.profile, str)
            or not _valid_name(binding.profile)
            or not isinstance(binding.host, str)
            or _workspace(binding.host) != binding.host
            or not isinstance(binding.principal, str)
            or not binding.principal
        ):
            raise ValueError("Invalid binding contents")
        return binding
    except (OSError, TypeError, ValueError):
        raise PoCError(
            f"Run {INSTALL_COMMAND} to configure the Serverless SSH kernel"
        ) from None


def _save(binding: Binding) -> None:
    path = binding_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _private_directory(path.parent)
    with NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as f:
        stage = Path(f.name)
        try:
            json.dump(asdict(binding), f)
            f.flush()
            os.fsync(f.fileno())
            stage.replace(path)
        finally:
            stage.unlink(missing_ok=True)


def cli_config_path() -> Path:
    return Path(
        os.environ.get("DATABRICKS_CONFIG_FILE") or Path.home() / ".databrickscfg"
    )


class CLILaunch:
    """One credential-free profile projection shared by the CLI and its proxy."""

    def __init__(self, profile: str, expected_host: str | None = None) -> None:
        source = cli_config_path()
        # Treat [DEFAULT] as an ordinary profile rather than inherited settings.
        config = configparser.ConfigParser(interpolation=None, default_section="\0")
        try:
            if not _valid_name(profile):
                raise ValueError("Invalid profile name")
            config.read(source, encoding="utf-8")
            section = config[profile]
            host = _workspace(section["host"])
            if expected_host is not None and host != expected_host:
                raise ValueError("Profile workspace changed")
            forbidden = (
                "token",
                "client_id",
                "client_secret",
                "password",
                "azure_client_id",
                "azure_client_secret",
                "azure_workspace_resource_id",
                "google_credentials",
            )
            if section.get("auth_type", _OAUTH) != _OAUTH or any(
                section.get(key) for key in forbidden
            ):
                raise ValueError("Profile is not a direct workspace CLI OAuth profile")
            # Only the canonical AWS form is supported when dropping routing IDs.
            routing_ids = any(
                section.get(key) for key in ("account_id", "workspace_id")
            )
            if routing_ids and not re.fullmatch(
                r"https://dbc-[a-z0-9]+(?:-[a-z0-9]+)*\.cloud\.databricks\.com", host
            ):
                raise ValueError("Profile routing IDs require a workspace-specific URL")
            storage = os.environ.get("DATABRICKS_AUTH_STORAGE") or config.get(
                "__settings__", "auth_storage", fallback=None
            )
        except (OSError, ValueError, KeyError, configparser.Error):
            raise PoCError(
                "Use an existing direct workspace CLI OAuth profile with "
                f"{INSTALL_COMMAND}"
            ) from None
        cli = shutil.which("databricks")
        if cli is None:
            raise PoCError(
                "Install Databricks CLI v1.30.0 and rerun Serverless SSH setup"
            )
        self.executable = str(Path(cli).resolve())
        self.profile = profile
        self.host = host
        self.cwd = str(Path(mkdtemp(prefix="jupyter-databricks-cli-")).resolve())
        try:
            cfg = Path(self.cwd) / "profiles"
            with os.fdopen(
                os.open(cfg, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
            ) as f:
                projected = configparser.ConfigParser(interpolation=None)
                # Routing IDs in the source profile must stay out of the CLI projection.
                projected[profile] = {"host": host, "auth_type": _OAUTH}
                projected.write(f)
            (Path(self.cwd) / "databricks").symlink_to(self.executable)
        except BaseException:
            self.close()
            raise
        self.env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("DATABRICKS_")
        }
        self.env.update(
            DATABRICKS_CONFIG_FILE=str(cfg),
            DATABRICKS_CONFIG_PROFILE=profile,
            DATABRICKS_AUTH_TYPE=_OAUTH,
            DATABRICKS_HOST=host,
            DATABRICKS_CLI_PATH=self.executable,
            PATH=os.pathsep.join((self.cwd, os.environ.get("PATH", os.defpath))),
        )
        if storage:
            self.env["DATABRICKS_AUTH_STORAGE"] = storage

    def close(self) -> None:
        shutil.rmtree(self.cwd)

    def command(self, *command: str) -> list[str]:
        return [self.executable, *command, "--profile", self.profile, "-o", "json"]

    def _read(self, *command: str) -> dict[str, Any]:
        result = subprocess.run(  # noqa: S603 - pinned path and fixed arguments
            self.command(*command),
            cwd=self.cwd,
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=_AUTH_DEADLINE,
            check=True,
        )
        payload = json.loads(result.stdout)
        if not isinstance(payload, dict):
            raise ValueError("Expected CLI JSON object")
        return payload

    def identity(
        self, *, setup: bool = False, read: Callable[..., dict[str, Any]] | None = None
    ) -> tuple[str, str]:
        read = self._read if read is None else read
        try:
            details = read("auth", "describe")
            account = details.get("details")
            if (
                details.get("status") != "success"
                or bool(details.get("account_id"))
                or not isinstance(account, dict)
                or account.get("auth_type") != _OAUTH
                or _workspace(account.get("host", "")) != self.host
            ):
                raise ValueError("Unexpected CLI workspace or authentication")
            user = read("current-user", "me")
            principal, username = user.get("id"), user.get("userName")
            if (
                type(principal) not in {str, int}
                or not str(principal).strip()
                or user.get("active") is not True
                or not isinstance(username, str)
                or not username.strip()
                or not username.isprintable()
            ):
                raise ValueError("Invalid active workspace principal")
            return str(principal), username
        except (OSError, subprocess.SubprocessError, TypeError, ValueError):
            if setup:
                login = shlex.join(
                    [
                        "databricks",
                        "auth",
                        "login",
                        "--host",
                        self.host,
                        "--profile",
                        self.profile,
                    ]
                )
                raise PoCError(
                    f"Run {login} in your terminal, then rerun setup"
                ) from None
            raise PoCError(
                f"CLI workspace authentication needs attention. Run {INSTALL_COMMAND}"
            ) from None


def confirm_binding(profile: str) -> None:
    launch = CLILaunch(profile)
    try:
        principal, username = launch.identity(setup=True)
        binding = Binding(profile, launch.host, principal)
        try:
            existing = load_binding()
        except PoCError:
            existing = None
        if existing == binding:
            return
        if not sys.stdin.isatty():
            raise PoCError(
                f"Run {INSTALL_COMMAND} in a terminal to confirm this profile"
            )
        print(f"Workspace {binding.host}\nSigned in as {username}")
        print(
            "The first cell can start Serverless compute, incur costs, "
            "and leave CLI setup assets."
        )
        if input("Use this workspace and user? [y/N] ").strip().casefold() not in {
            "y",
            "yes",
        }:
            raise PoCError("Serverless SSH setup was not confirmed")
        try:
            _save(binding)
        except (OSError, ValueError):
            raise PoCError(
                "Could not save the owner-only Serverless SSH binding"
            ) from None
    finally:
        launch.close()
