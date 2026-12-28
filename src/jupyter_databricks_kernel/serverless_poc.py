"""Local, transport-injected proof of the serverless sync-before-cell contract.

This module does not open an SSH connection or call Databricks. Adapters must
provide Workspace Files readback and one persistent remote Python session.
"""

from __future__ import annotations

import os
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Protocol
from urllib.parse import urlsplit

from ._serverless_worker import snapshot_digest
from .config import Config
from .sync import FileSync


class PoCError(RuntimeError):
    """A cell was blocked before remote submission."""


class UnknownExecution(RuntimeError):
    """The cell may have run; it must never be submitted automatically again."""


class WorkspaceFiles(Protocol):
    """Operations on one dedicated Workspace Files directory."""

    @property
    def host(self) -> str: ...

    @property
    def profile(self) -> str: ...

    @property
    def identity(self) -> str: ...

    @property
    def root(self) -> str: ...

    def inventory(self) -> set[str]: ...
    def read(self, path: str) -> bytes: ...
    def write(self, path: str, data: bytes, *, overwrite: bool) -> None: ...
    def delete(self, path: str) -> None: ...


class PythonSession(Protocol):
    """One already-connected, persistent remote Python process."""

    @property
    def host(self) -> str: ...

    @property
    def profile(self) -> str: ...

    @property
    def identity(self) -> str: ...

    @property
    def session_id(self) -> str: ...

    @property
    def working_directory(self) -> str: ...

    @property
    def import_root(self) -> str: ...

    def execute(self, code: str) -> object:
        """Return user-code errors as results; raise only for transport uncertainty."""
        ...


@dataclass(frozen=True)
class Destination:
    host: str
    profile: str
    user: str
    workspace_root: str
    session_id: str

    def __post_init__(self) -> None:
        root = PurePosixPath(self.workspace_root)
        host = urlsplit(self.host)
        if (
            host.scheme != "https"
            or not host.hostname
            or host.username is not None
            or host.password is not None
            or host.path
            or host.query
            or host.fragment
            or not self.profile
            or not self.user
            or not self.session_id
            or ".." in root.parts
            or root.parts[:3] != ("/", "Users", self.user)
            or len(root.parts) < 4
            or str(root) != self.workspace_root
        ):
            raise ValueError("A dedicated canonical /Users/<user>/... root is required")

    @property
    def remote_root(self) -> str:
        return "/Workspace" + self.workspace_root


@dataclass(frozen=True)
class Snapshot:
    files: dict[str, bytes]
    snapshot_id: str

    @classmethod
    def capture(
        cls, selector: FileSync, *, excluded_paths: tuple[Path, ...] = ()
    ) -> Snapshot:
        """Freeze selected bytes, applying the classic selection and size rules."""
        if not selector.config.sync.enabled:
            raise PoCError("File sync must be enabled for this PoC")
        source = selector._get_source_path()
        root = source.resolve()
        if not root.is_dir():
            raise PoCError("Source directory is missing")
        excluded = tuple(path.resolve() for path in excluded_paths)

        def is_private(path: Path) -> bool:
            return any(path.is_relative_to(private) for private in excluded)

        if is_private(root):
            raise PoCError("The source directory is reserved for local configuration")
        for directory, dirs, filenames in os.walk(root):
            dirs[:] = [name for name in dirs if not is_private(Path(directory) / name)]
            for name in (*dirs, *filenames):
                candidate = Path(directory) / name
                if (
                    not is_private(candidate)
                    and not selector._should_exclude(candidate, root)
                    and candidate.is_symlink()
                ):
                    raise PoCError(f"Symlink in source: {name}")
        paths = [
            path
            for path in selector._get_all_files()
            if not is_private(root / path.relative_to(source))
        ]
        selector._validate_sizes(paths, root)
        files: dict[str, bytes] = {}
        folded: set[str] = set()
        for path in paths:
            try:
                relative = path.resolve().relative_to(root)
            except ValueError as exc:
                raise PoCError("Selected path escapes the source root") from exc
            name = relative.as_posix()
            local_parts = path.relative_to(selector._get_source_path()).parts
            if (
                path.is_symlink()
                or any(
                    root.joinpath(*local_parts[:i]).is_symlink()
                    for i in range(1, len(local_parts))
                )
                or ".." in local_parts
                or name.casefold() == "sentinel.keep"
                or name != unicodedata.normalize("NFC", name)
                or name.casefold() in folded
            ):
                raise PoCError(f"Unsafe selected path: {name}")
            folded.add(name.casefold())
            data = path.read_bytes()
            if _looks_sensitive(name, data):
                raise PoCError(f"Unreviewed credential candidate: {name}")
            files[name] = data
        return cls(files, snapshot_digest(files))


def _looks_sensitive(name: str, data: bytes) -> bool:
    if Path(name).name.lower() in {".env", ".databrickscfg", "id_rsa", "id_ed25519"}:
        return True
    return bool(
        re.search(rb"(?i)(dapi[0-9a-f]{20,}|private key|client_secret\s*=)", data)
    )


@dataclass
class SyncJournal:
    snapshot_id: str
    writes: tuple[str, ...]
    deletes: tuple[str, ...]
    acknowledged: list[str] = field(default_factory=list)


class ServerlessPoC:
    """Guard one cell dispatch with owned-path sync and exact readback."""

    def __init__(
        self,
        config: Config,
        destination: Destination,
        workspace: WorkspaceFiles,
        session: PythonSession,
        *,
        sentinel: bytes,
    ) -> None:
        self.selector = FileSync(config, "serverless-poc")
        self.destination = destination
        self.workspace = workspace
        self.session = session
        self.sentinel = sentinel
        self.manifest: dict[str, bytes] = {}
        self.journal: SyncJournal | None = None
        self.unknown = False
        self.submissions = 0
        self.last_snapshot_id: str | None = None

    def _check_session(self) -> None:
        if (
            self.workspace.host != self.destination.host
            or self.workspace.profile != self.destination.profile
            or self.workspace.identity != self.destination.user
            or self.workspace.root != self.destination.workspace_root
            or self.session.host != self.destination.host
            or self.session.profile != self.destination.profile
            or self.session.identity != self.workspace.identity
            or self.session.session_id != self.destination.session_id
            or self.session.working_directory != self.destination.remote_root
            or self.session.import_root != self.destination.remote_root
        ):
            raise PoCError("SSH identity, session, or project root changed")

    def _sync(self, snapshot: Snapshot) -> None:
        existing = self.workspace.inventory()
        if (
            "sentinel.keep" not in existing
            or self.workspace.read("sentinel.keep") != self.sentinel
        ):
            raise PoCError("Remote sentinel changed or is missing")
        prior_journal = self.journal
        if prior_journal and prior_journal.snapshot_id != snapshot.snapshot_id:
            raise PoCError("Retry requires the same frozen snapshot")
        pending_writes = set(prior_journal.writes) if prior_journal else set()
        if existing - {"sentinel.keep"} - self.manifest.keys() - pending_writes:
            raise PoCError("Remote destination contains unowned files")
        for name in existing & pending_writes - self.manifest.keys():
            if self.workspace.read(name) != snapshot.files[name]:
                raise PoCError(f"Partial new file requires manual review: {name}")
        for name, last_bytes in self.manifest.items():
            if name not in existing:
                if prior_journal is None or name not in prior_journal.deletes:
                    raise PoCError(f"Owned file disappeared: {name}")
                continue
            actual = self.workspace.read(name)
            permitted = {last_bytes}
            if prior_journal is not None and name in prior_journal.writes:
                permitted.add(snapshot.files[name])
            if actual not in permitted:
                raise PoCError(f"Owned file drifted: {name}")
        writes = tuple(
            name
            for name, data in sorted(snapshot.files.items())
            if name not in existing or self.workspace.read(name) != data
        )
        deletes = tuple(
            sorted((self.manifest.keys() - snapshot.files.keys()) & existing)
        )
        self.journal = SyncJournal(
            snapshot.snapshot_id,
            tuple(sorted(set(writes) | pending_writes)),
            tuple(
                sorted(
                    set(deletes)
                    | (set(prior_journal.deletes) if prior_journal else set())
                )
            ),
            list(prior_journal.acknowledged) if prior_journal else [],
        )
        for name in writes:
            self.workspace.write(
                name, snapshot.files[name], overwrite=name in self.manifest
            )
            self.journal.acknowledged.append(f"write:{name}")
        for name in deletes:
            self.workspace.delete(name)
            self.journal.acknowledged.append(f"delete:{name}")
        expected = set(snapshot.files) | {"sentinel.keep"}
        if self.workspace.inventory() != expected:
            raise PoCError("Remote inventory does not match snapshot")
        if self.workspace.read("sentinel.keep") != self.sentinel:
            raise PoCError("Remote sentinel changed")
        for name, data in snapshot.files.items():
            if self.workspace.read(name) != data:
                raise PoCError(f"Remote readback differs: {name}")
        self.manifest = dict(snapshot.files)
        self.journal = None
        self.last_snapshot_id = snapshot.snapshot_id

    def execute(self, code: str) -> object:
        if self.unknown:
            raise UnknownExecution(
                "Previous cell outcome is UNKNOWN; start a fresh session"
            )
        snapshot = Snapshot.capture(self.selector)
        self._check_session()
        self._sync(snapshot)
        self._check_session()
        self.submissions += 1
        self.unknown = True
        try:
            result = self.session.execute(code)
        except Exception as exc:
            raise UnknownExecution("Cell outcome is UNKNOWN after dispatch") from exc
        self.unknown = False
        return result
