"""File synchronization to Databricks cluster.

This module implements file synchronization. It always excludes the .databricks
directory. When use_gitignore is enabled, .gitignore patterns are also applied.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import io
import json
import logging
import os
import posixpath
import re
import stat
import tempfile
import time
import zipfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

import pathspec
from databricks.sdk import WorkspaceClient
from pathspec.pattern import Pattern

from . import __version__
from .config import is_workspace_mount_path

if TYPE_CHECKING:
    from .config import Config
    from .executor import DatabricksExecutor

logger = logging.getLogger(__name__)

# Sync progress callback type
# Args: message string (e.g., "Collecting files... 10/50")
SyncProgressCallback = Callable[[str], None]

CACHE_FILE_NAME = ".jupyter-databricks-kernel-cache.json"
CACHE_VERSION = 2

# Default patterns that are always excluded, matching Databricks CLI behavior.
# See: https://github.com/databricks/cli/blob/main/libs/git/view.go
DEFAULT_EXCLUDE_PATTERNS = [
    ".databricks",
    ".git",
    ".venv",
    CACHE_FILE_NAME,  # Exclude legacy cache file in project root
]

# The Command Execution API accepts the Python command as a string. Keep each
# Base64 payload below 1 MiB with room for the Python wrapper and path text.
COMMAND_API_MAX_COMMAND_BYTES = 1024 * 1024
COMMAND_API_COMMAND_HEADROOM_BYTES = 64 * 1024
COMMAND_API_BINARY_CHUNK_SIZE = (
    (COMMAND_API_MAX_COMMAND_BYTES - COMMAND_API_COMMAND_HEADROOM_BYTES) // 4
) * 3

# Remote helper code for the setup steps. The driver's /tmp is shared, so
# another local user could pre-create the extraction directory (or its parent)
# as a symlink or as their own directory, or swap it between steps, and have
# the extracted project imported by this kernel. The helpers refuse such paths
# before anything is deleted or written. Every setup step defines them (the
# steps share one namespace and delete them again). Expects `os` to be defined.
#
# _jdk_check_parent: the direct parent must be a real directory owned by the
#   current user or root and not writable by group or others. A root-owned
#   sticky directory such as /tmp is also accepted (others cannot rename or
#   delete entries there).
# _jdk_check_leaf: the extraction directory must be a real directory owned by
#   the current user and must hold the marker file the kernel creates right
#   after it makes the directory, so a directory the kernel did not create
#   (/home/<user>, /opt/app, ...) is never deleted; with strict=True it must
#   also have no group or other permissions (the kernel creates it with mode
#   0o700). marked=False skips the marker check, for the moment between
#   creating the directory and creating the marker.
EXTRACT_DIR_MARKER = ".jupyter_databricks_kernel"

EXTRACT_DIR_HELPERS_CODE = f"""\
def _jdk_check_parent(path):
    import stat

    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise RuntimeError(
            "Refusing to use parent directory " + path
            + ": it is not a real directory (symlink or file)."
            + " Nothing was deleted."
        )
    uid = os.getuid()
    root_sticky = st.st_uid == 0 and bool(st.st_mode & stat.S_ISVTX)
    if st.st_uid not in (uid, 0) or (st.st_mode & 0o022 and not root_sticky):
        raise RuntimeError(
            "Refusing to use parent directory " + path
            + ": it must be owned by the current user (uid " + str(uid)
            + ") or root and not be writable by group or others (owner uid "
            + str(st.st_uid) + ", mode " + oct(st.st_mode & 0o7777) + ")."
            + " Nothing was deleted."
        )


def _jdk_check_leaf(path, strict, marked=True):
    import stat

    # The non-strict check runs before the old directory is deleted; the
    # strict checks run after it was recreated, so they report a refused write.
    tail = " Nothing was written to it." if strict else " Nothing was deleted."
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode):
        raise RuntimeError(
            "Refusing to use extraction directory " + path
            + ": it is a symlink." + tail
        )
    if not stat.S_ISDIR(st.st_mode):
        raise RuntimeError(
            "Refusing to use extraction directory " + path
            + ": it is not a directory." + tail
        )
    if st.st_uid != os.getuid():
        raise RuntimeError(
            "Refusing to use extraction directory " + path
            + ": it is owned by uid " + str(st.st_uid)
            + ", not the current user (uid " + str(os.getuid()) + ")." + tail
        )
    if strict and st.st_mode & 0o077:
        raise RuntimeError(
            "Refusing to use extraction directory " + path
            + ": it is accessible by group or others (mode "
            + oct(st.st_mode & 0o7777) + ")." + tail
        )
    if marked:
        marker = path + "/{EXTRACT_DIR_MARKER}"
        mst = os.lstat(marker) if os.path.lexists(marker) else None
        if mst is None or not stat.S_ISREG(mst.st_mode) or mst.st_uid != os.getuid():
            raise RuntimeError(
                "Refusing to use extraction directory " + path
                + ": it has no {EXTRACT_DIR_MARKER} marker file created by"
                + " this kernel, so it may hold other data." + tail
                + " Remove or rename it yourself, or set"
                + " sync.workspace_extract_dir to a new dedicated directory."
            )
"""


def get_cache_dir() -> Path:
    """Get XDG-compliant cache directory path.

    Returns the cache directory following XDG Base Directory specification:
    - If $XDG_CACHE_HOME is set: $XDG_CACHE_HOME/jupyter-databricks-kernel
    - Otherwise: ~/.cache/jupyter-databricks-kernel

    Note: The directory is NOT created by this function. It will be created
    by save() when the cache is written.

    Returns:
        Path to the cache directory.
    """
    xdg_cache = os.environ.get("XDG_CACHE_HOME")
    if xdg_cache:
        base = Path(xdg_cache)
    else:
        base = Path.home() / ".cache"

    return base / "jupyter-databricks-kernel"


def get_project_hash(source_path: Path) -> str:
    """Generate a unique hash for the project based on absolute path.

    Uses SHA-256 hash of the resolved absolute path, truncated to 16 characters.
    This provides sufficient uniqueness while keeping filenames reasonable.

    Args:
        source_path: Path to the project source directory.

    Returns:
        16-character hexadecimal hash string.
    """
    abs_path = str(source_path.resolve())
    return hashlib.sha256(abs_path.encode()).hexdigest()[:16]


def count_command_api_base64_chunks(size_bytes: int) -> int:
    """Count how many Command API chunks are needed for a payload size."""
    return max(
        1,
        (size_bytes + COMMAND_API_BINARY_CHUNK_SIZE - 1)
        // COMMAND_API_BINARY_CHUNK_SIZE,
    )


def iter_command_api_base64_chunks(zip_data: bytes) -> Iterator[str]:
    """Encode zip data in independently decodable Base64 chunks.

    Each binary chunk is sized so the encoded text plus command wrapper stays
    under the expected Command API command-size budget.
    """
    if not zip_data:
        yield ""
        return
    for i in range(0, len(zip_data), COMMAND_API_BINARY_CHUNK_SIZE):
        yield base64.b64encode(zip_data[i : i + COMMAND_API_BINARY_CHUNK_SIZE]).decode(
            "ascii"
        )


def build_command_api_chunk_write_command(
    cluster_zip_path: str,
    chunk_b64: str,
    mode: str,
) -> str:
    """Build a remote command that writes one decoded chunk to the zip file."""
    return f'''
import base64
with open("{cluster_zip_path}", "{mode}") as f:
    f.write(base64.b64decode("{chunk_b64}"))
'''


def build_command_api_archive_cleanup_command(cluster_zip_path: str) -> str:
    """Build a remote command that removes a transferred project archive."""
    return f'''
import os
try:
    os.remove("{cluster_zip_path}")
except FileNotFoundError:
    pass
'''


class FileSizeError(Exception):
    """Exception raised when file size limits are exceeded."""

    pass


class SetupError(RuntimeError):
    """Raised when a remote project setup step cannot be completed."""

    def __init__(self, description: str, error: str | None) -> None:
        self.description = description
        self.error = error
        super().__init__(f"Setup failed at '{description}': {error}")


@dataclass
class SyncStats:
    """Statistics for file synchronization."""

    changed_files: int = 0
    changed_size: int = 0
    skipped_files: int = 0
    total_files: int = 0
    sync_duration: float = 0.0
    cluster_zip_path: str = ""
    deleted_files: int = 0
    upload_duration: float = 0.0
    total_duration: float = 0.0
    source_size: int = 0
    archive_size: int = 0
    chunk_count: int = 0
    remote_calls: int = 0
    mode: str = "full"
    discovery_duration: float = 0.0
    change_detection_duration: float = 0.0
    archive_creation_duration: float = 0.0
    context_setup_duration: float = 0.0
    transfer_duration: float = 0.0
    remote_apply_duration: float = 0.0
    path_setup_duration: float = 0.0


@dataclass(frozen=True)
class SyncPlan:
    """One local discovery/change-analysis result for a sync attempt."""

    all_files: tuple[Path, ...]
    file_sizes: Mapping[Path, int]
    changed_files: tuple[Path, ...]
    deleted_files: tuple[str, ...]
    computed_hashes: Mapping[str, str]
    stats: SyncStats
    initial_apply_required: bool = False

    def __post_init__(self) -> None:
        """Defensively freeze the decision data retained between plan and apply."""
        object.__setattr__(self, "all_files", tuple(self.all_files))
        object.__setattr__(self, "file_sizes", MappingProxyType(dict(self.file_sizes)))
        object.__setattr__(self, "changed_files", tuple(self.changed_files))
        object.__setattr__(self, "deleted_files", tuple(self.deleted_files))
        object.__setattr__(
            self, "computed_hashes", MappingProxyType(dict(self.computed_hashes))
        )

    @property
    def has_changes(self) -> bool:
        """Whether cached local content differs from the previous attempt."""
        return bool(self.changed_files or self.deleted_files)

    @property
    def requires_apply(self) -> bool:
        """Whether this attempt must upload and prepare the remote project."""
        return self.initial_apply_required or self.has_changes


@dataclass
class FileCache:
    """MD5 hash-based file cache for change detection.

    Design note:
        The changed_files tracking is used for statistics display only.
        This implementation intentionally does NOT use incremental upload,
        because all files are bundled into a single zip archive for atomic
        deployment to DBFS.
    """

    source_path: Path
    _cache: dict[str, str] = field(default_factory=dict)
    _mtimes: dict[str, int] = field(default_factory=dict)
    _sizes: dict[str, int] = field(default_factory=dict)
    _ctimes: dict[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Load cache from file after initialization."""
        self._load()

    @functools.cached_property
    def cache_path(self) -> Path:
        """Get the cache file path.

        Returns XDG-compliant cache path:
        $XDG_CACHE_HOME/jupyter-databricks-kernel/<project_hash>.json
        or ~/.cache/jupyter-databricks-kernel/<project_hash>.json

        Note: This is a cached_property to avoid recalculating the hash
        on every access. The source_path is immutable after initialization.
        """
        cache_dir = get_cache_dir()
        project_hash = get_project_hash(self.source_path)
        return cache_dir / f"{project_hash}.json"

    def _load(self) -> None:
        """Load cache from file. Falls back to empty cache on error."""
        if not self.cache_path.exists():
            return

        try:
            with open(self.cache_path) as f:
                data: dict[str, Any] = json.load(f)

            # Validate version
            if data.get("version") != CACHE_VERSION:
                logger.warning("Cache version mismatch, resetting cache")
                self._cache = {}
                self._mtimes = {}
                self._sizes = {}
                self._ctimes = {}
                return

            self._cache = data.get("files", {})
            self._mtimes = {
                path: int(mtime)
                for path, mtime in data.get("mtimes", {}).items()
                if isinstance(path, str)
            }
            self._sizes = {
                path: int(size)
                for path, size in data.get("sizes", {}).items()
                if isinstance(path, str)
            }
            self._ctimes = {
                path: int(ctime)
                for path, ctime in data.get("ctimes", {}).items()
                if isinstance(path, str)
            }
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("Failed to load cache, resetting: %s", e)
            self._cache = {}
            self._mtimes = {}
            self._sizes = {}
            self._ctimes = {}

    def save(self) -> None:
        """Save cache to file atomically.

        Uses a secure temporary file and atomic rename to prevent corruption
        from concurrent access, crashes, or symlink attacks.
        """
        fd = None
        tmp_path = None
        try:
            # Ensure cache directory exists
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)

            # Preserve permissions from existing file if present
            original_mode = None
            if self.cache_path.exists():
                original_mode = self.cache_path.stat().st_mode

            data = {
                "version": CACHE_VERSION,
                "files": self._cache,
                "mtimes": self._mtimes,
                "sizes": self._sizes,
                "ctimes": self._ctimes,
            }

            # Create secure temporary file in same directory (for atomic rename)
            # O_EXCL prevents symlink attacks, unique name prevents collisions
            fd, tmp_path_str = tempfile.mkstemp(
                suffix=".tmp",
                prefix=".cache-",
                dir=self.cache_path.parent,
            )
            tmp_path = Path(tmp_path_str)

            with os.fdopen(fd, "w") as f:
                fd = None  # fd is now owned by the file object
                json.dump(data, f, indent=2)
                # Flush and fsync for crash safety
                f.flush()
                os.fsync(f.fileno())

            # Restore original permissions if they existed
            if original_mode is not None:
                os.chmod(tmp_path, stat.S_IMODE(original_mode))

            # Atomic rename (works on both POSIX and Windows)
            os.replace(tmp_path, self.cache_path)
            tmp_path = None  # Rename succeeded, no cleanup needed
        except OSError as e:
            logger.warning("Failed to save cache: %s", e)
        finally:
            # Clean up: close fd if still open, remove temp file if exists
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    @staticmethod
    def compute_hash(file_path: Path) -> str:
        """Compute MD5 hash of a file.

        Uses hashlib.file_digest() for memory-efficient chunked reading,
        which prevents memory pressure when processing large files.

        Args:
            file_path: Path to the file.

        Returns:
            MD5 hash as hexadecimal string.
        """
        # MD5 is used for change detection only, not for security purposes.
        # Pass a callable to set usedforsecurity=False for FIPS compliance.
        with open(file_path, "rb") as f:
            return hashlib.file_digest(
                f, lambda: hashlib.md5(usedforsecurity=False)
            ).hexdigest()

    @staticmethod
    def _hash_worker_count(total_files: int) -> int:
        """Choose a bounded worker count for parallel file hashing."""
        if total_files <= 0:
            return 1
        default_workers = min(32, (os.cpu_count() or 1) + 4)
        return min(total_files, default_workers)

    def _compute_file_hash(
        self, index: int, file_path: Path
    ) -> tuple[int, Path, str | None, str | None]:
        """Compute one file hash and return enough context for cache comparison."""
        try:
            rel_path = str(file_path.relative_to(self.source_path))
            return index, file_path, rel_path, self.compute_hash(file_path)
        except OSError:
            return index, file_path, None, None

    def _stat_file(self, file_path: Path) -> os.stat_result | None:
        """Return file stat data, or None when the file cannot be read."""
        try:
            return file_path.stat()
        except OSError:
            return None

    def _metadata_matches(self, rel_path: str, stat_result: os.stat_result) -> bool:
        """Return whether cached mtime/size metadata matches current file state."""
        return (
            self._cache.get(rel_path) is not None
            and self._mtimes.get(rel_path) == stat_result.st_mtime_ns
            and self._sizes.get(rel_path) == stat_result.st_size
            and self._ctimes.get(rel_path) == stat_result.st_ctime_ns
        )

    def get_changed_files(
        self,
        files: list[Path],
        file_sizes: dict[Path, int] | None = None,
        on_progress: Callable[[str], None] | None = None,
    ) -> tuple[list[Path], SyncStats, dict[str, str]]:
        """Get list of changed files and sync statistics.

        Args:
            files: List of file paths to check.
            file_sizes: Optional dict of pre-computed file sizes (path -> size).
                If provided, sizes are reused instead of calling stat() again.
            on_progress: Optional callback for progress updates.

        Returns:
            Tuple of (changed files list, sync statistics, computed hashes).
            The computed hashes dict maps relative paths to their MD5 hashes,
            which can be passed to update() to avoid recomputing.
        """
        changed: list[Path] = []
        stats = SyncStats(total_files=len(files))
        computed_hashes: dict[str, str] = {}
        total = len(files)

        hash_results: list[tuple[int, Path, str | None, str | None] | None] = [
            None
        ] * total
        files_to_hash: list[tuple[int, Path]] = []
        for index, file_path in enumerate(files):
            try:
                rel_path = str(file_path.relative_to(self.source_path))
            except ValueError:
                hash_results[index] = (index, file_path, None, None)
                continue

            stat_result = self._stat_file(file_path)
            if stat_result is None:
                hash_results[index] = (index, file_path, None, None)
                continue

            if self._metadata_matches(rel_path, stat_result):
                metadata_cached_hash = self._cache[rel_path]
                computed_hashes[rel_path] = metadata_cached_hash
                stats.skipped_files += 1
            else:
                files_to_hash.append((index, file_path))

        if files_to_hash:
            max_workers = self._hash_worker_count(len(files_to_hash))
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = [
                    executor.submit(self._compute_file_hash, i, file_path)
                    for i, file_path in files_to_hash
                ]
                for completed, future in enumerate(as_completed(futures), start=1):
                    if on_progress:
                        on_progress(
                            f"Hashing files... {completed}/{len(files_to_hash)}"
                        )
                    (
                        result_index,
                        result_file_path,
                        result_rel_path,
                        result_hash,
                    ) = future.result()
                    hash_results[result_index] = (
                        result_index,
                        result_file_path,
                        result_rel_path,
                        result_hash,
                    )

        for result in hash_results:
            if result is None:
                continue
            _, result_file_path, result_rel_path, result_hash = result

            if result_rel_path is not None and result_hash is not None:
                computed_hashes[result_rel_path] = result_hash
                result_cached_hash = self._cache.get(result_rel_path)

                if result_hash != result_cached_hash:
                    changed.append(result_file_path)
                    stats.changed_files += 1
                    # Reuse pre-computed size if available
                    if file_sizes and result_file_path in file_sizes:
                        stats.changed_size += file_sizes[result_file_path]
                    else:
                        try:
                            stats.changed_size += result_file_path.stat().st_size
                        except OSError:
                            pass
                else:
                    stats.skipped_files += 1
            else:
                # File read error, treat as changed
                changed.append(result_file_path)
                stats.changed_files += 1

        return changed, stats, computed_hashes

    def update(
        self,
        files: Sequence[Path],
        computed_hashes: Mapping[str, str] | None = None,
    ) -> None:
        """Update cache with current file hashes.

        Args:
            files: File paths to update.
            computed_hashes: Optional mapping of pre-computed hashes
                (rel_path -> hash).
                If provided, hashes are reused instead of recomputing.
        """
        for file_path in files:
            try:
                rel_path = str(file_path.relative_to(self.source_path))
                if computed_hashes and rel_path in computed_hashes:
                    self._cache[rel_path] = computed_hashes[rel_path]
                else:
                    self._cache[rel_path] = self.compute_hash(file_path)
                stat_result = self._stat_file(file_path)
                if stat_result is not None:
                    self._mtimes[rel_path] = stat_result.st_mtime_ns
                    self._sizes[rel_path] = stat_result.st_size
                    self._ctimes[rel_path] = stat_result.st_ctime_ns
            except OSError:
                pass  # Skip files that can't be read

    def clear(self) -> None:
        """Clear the cache."""
        self._cache = {}
        self._mtimes = {}
        self._sizes = {}
        self._ctimes = {}

    def get_deleted_files(self, current_files: list[Path]) -> list[str]:
        """Get list of files that exist in cache but not in current files.

        Args:
            current_files: List of currently existing file paths.

        Returns:
            List of relative paths of deleted files.
        """
        current_rel_paths = {
            str(f.relative_to(self.source_path)) for f in current_files
        }
        return [
            rel_path
            for rel_path in self._cache.keys()
            if rel_path not in current_rel_paths
        ]

    def remove(self, rel_path: str) -> None:
        """Remove a file from the cache.

        Args:
            rel_path: Relative path of the file to remove.
        """
        self._cache.pop(rel_path, None)
        self._mtimes.pop(rel_path, None)
        self._sizes.pop(rel_path, None)
        self._ctimes.pop(rel_path, None)

    def has_any_changed(self, files: list[Path]) -> bool:
        """Check if any file has changed, with early return on first change.

        This is more efficient than get_changed_files() when you only need
        to know if sync is needed, as it stops at the first changed file.

        Args:
            files: List of file paths to check.

        Returns:
            True if any file has changed, False otherwise.
        """
        for file_path in files:
            try:
                rel_path = str(file_path.relative_to(self.source_path))
                stat_result = self._stat_file(file_path)
                if stat_result is None:
                    return True

                if self._metadata_matches(rel_path, stat_result):
                    continue

                current_hash = self.compute_hash(file_path)
                cached_hash = self._cache.get(rel_path)
                if current_hash != cached_hash:
                    return True
                self._mtimes[rel_path] = stat_result.st_mtime_ns
                self._sizes[rel_path] = stat_result.st_size
                self._ctimes[rel_path] = stat_result.st_ctime_ns
            except OSError:
                # File read error, treat as changed
                return True
        return False


class FileSync:
    """Synchronizes local files to Databricks cluster.

    The exclusion logic follows this priority:
    1. .databricks directory (always excluded)
    2. .gitignore patterns (only when use_gitignore is True)
    3. User-configured exclude patterns from config file
    """

    def __init__(
        self,
        config: Config,
        session_id: str,
        client: WorkspaceClient | None = None,
        caller: str = "jupyter-databricks-kernel",
    ) -> None:
        """Initialize file sync.

        Args:
            config: Kernel configuration.
            session_id: Session identifier for DBFS paths.
            client: Optional WorkspaceClient instance for dependency injection.
                If not provided, a client will be created lazily when needed.
            caller: Identifier for the calling tool, used for execution
                attribution in Databricks audit logs via the User-Agent header.
        """
        import re

        self.config = config
        self.client = client
        self.caller = caller
        # Validate session_id format to prevent path traversal
        if not re.match(r"^[a-zA-Z0-9_-]+$", session_id):
            raise ValueError(f"Invalid session_id format: {session_id}")
        self.session_id = session_id
        self._synced = False
        self._pathspec: pathspec.PathSpec[Pattern] | None = None
        self._pathspec_mtime: float = 0.0
        self._file_cache: FileCache | None = None
        self._command_context_id: str | None = None
        self._transfer_context_id: str | None = None
        self._cluster_zip_path: str | None = None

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

    def _sanitize_path_component(self, value: str) -> str:
        """Sanitize a string for safe use in file paths.

        Prevents path traversal attacks by removing dangerous characters.

        Args:
            value: The string to sanitize.

        Returns:
            A sanitized string safe for use in paths.
        """
        # Remove path traversal sequences
        sanitized = value.replace("..", "").replace("/", "_").replace("\\", "_")
        # Keep only alphanumeric, dots, hyphens, underscores, and @
        sanitized = re.sub(r"[^a-zA-Z0-9._@-]", "_", sanitized)
        # Remove leading/trailing dots and spaces
        sanitized = sanitized.strip(". ")
        # Ensure non-empty
        return sanitized or "unknown"

    def _get_source_path(self) -> Path:
        """Get the source directory path.

        If pyproject.toml was found, resolves source relative to its location.
        Otherwise, falls back to cwd for backward compatibility.

        Returns:
            Path to the source directory.
        """
        source = self.config.sync.source
        if source.startswith("./"):
            source = source[2:]

        # Use base_path (pyproject.toml location) if available, otherwise cwd
        base = self.config.base_path if self.config.base_path else Path.cwd()
        return base / source

    def _load_gitignore_spec(self, source_path: Path) -> pathspec.PathSpec[Pattern]:
        """Load and cache the combined PathSpec from default and configured patterns.

        This method combines patterns from:
        1. DEFAULT_EXCLUDE_PATTERNS (always applied)
        2. .gitignore file (only when use_gitignore is True)
        3. User-configured exclude patterns

        Args:
            source_path: The source directory path.

        Returns:
            A PathSpec object for matching files to exclude.
        """
        gitignore_path = source_path / ".gitignore"
        gitignore_mtime = 0.0

        # Only check .gitignore mtime if use_gitignore is enabled
        if self.config.sync.use_gitignore and gitignore_path.exists():
            try:
                gitignore_mtime = gitignore_path.stat().st_mtime
            except OSError:
                pass

        # Return cached spec if .gitignore hasn't changed
        if self._pathspec is not None and gitignore_mtime == self._pathspec_mtime:
            return self._pathspec

        # Combine all patterns
        all_patterns: list[str] = []

        # Add default patterns
        all_patterns.extend(DEFAULT_EXCLUDE_PATTERNS)

        # Add .gitignore patterns only when use_gitignore is True
        if self.config.sync.use_gitignore and gitignore_path.exists():
            try:
                with open(gitignore_path) as f:
                    for line in f:
                        line = line.strip()
                        # Skip empty lines and comments
                        if line and not line.startswith("#"):
                            all_patterns.append(line)
            except OSError:
                pass  # Ignore read errors

        # Add user-configured patterns
        all_patterns.extend(self.config.sync.exclude)

        # Create and cache the PathSpec
        self._pathspec = pathspec.PathSpec.from_lines("gitwildmatch", all_patterns)
        self._pathspec_mtime = gitignore_mtime

        return self._pathspec

    def _should_exclude(self, path: Path, base_path: Path) -> bool:
        """Check if a path should be excluded from sync.

        Uses gitignore-style pattern matching, similar to Databricks CLI.

        Args:
            path: Path to check.
            base_path: Base directory path.

        Returns:
            True if the path should be excluded.
        """
        spec = self._load_gitignore_spec(base_path)
        rel_path = str(path.relative_to(base_path))

        # For directories, also check with trailing slash (gitignore convention)
        if path.is_dir():
            return spec.match_file(rel_path) or spec.match_file(rel_path + "/")

        return spec.match_file(rel_path)

    def _get_file_cache(self) -> FileCache:
        """Get or create the file cache.

        Returns:
            The FileCache instance.
        """
        if self._file_cache is None:
            self._file_cache = FileCache(self._get_source_path())
        return self._file_cache

    def _get_all_files(
        self,
        on_progress: SyncProgressCallback | None = None,
    ) -> list[Path]:
        """Get all non-excluded files in the source directory.

        Args:
            on_progress: Optional callback for progress updates.

        Returns:
            List of file paths.
        """
        source_path = self._get_source_path()
        if not source_path.exists():
            return []

        files: list[Path] = []
        for root, dirs, filenames in os.walk(source_path):
            root_path = Path(root)

            # Filter out excluded directories
            dirs[:] = [
                d for d in dirs if not self._should_exclude(root_path / d, source_path)
            ]

            for filename in filenames:
                file_path = root_path / filename
                if file_path.is_file() and not self._should_exclude(
                    file_path, source_path
                ):
                    files.append(file_path)
                    if on_progress:
                        on_progress(f"Collecting files... {len(files)}")

        return files

    def invalidate_context_setup(self) -> None:
        """Require the next file sync to apply project setup in the new context."""
        self._synced = False

    def needs_sync(self) -> bool:
        """Check if files need to be synchronized using hash-based detection.

        Returns:
            True if sync is needed.
        """
        if not self.config.sync.enabled:
            return False
        if not self._synced:
            return True

        all_files = self._get_all_files()
        file_cache = self._get_file_cache()
        return bool(
            file_cache.get_deleted_files(all_files)
            or file_cache.has_any_changed(all_files)
        )

    def create_sync_plan(
        self, on_progress: SyncProgressCallback | None = None
    ) -> SyncPlan | None:
        """Discover and analyse files once for a possible sync attempt."""
        if not self.config.sync.enabled:
            return None

        return self._build_sync_plan(on_progress=on_progress)

    def _build_sync_plan(
        self, on_progress: SyncProgressCallback | None = None
    ) -> SyncPlan:
        """Build a plan without applying the public enabled-setting guard."""

        source_path = self._get_source_path()
        discovery_start = time.perf_counter()
        all_files = self._get_all_files(on_progress=on_progress)
        file_sizes = self._validate_sizes(all_files, source_path)
        discovery_duration = time.perf_counter() - discovery_start

        file_cache = self._get_file_cache()
        change_detection_start = time.perf_counter()
        changed_files, stats, computed_hashes = file_cache.get_changed_files(
            all_files, file_sizes, on_progress=on_progress
        )
        stats.change_detection_duration = time.perf_counter() - change_detection_start
        stats.discovery_duration = discovery_duration
        stats.total_files = len(all_files)
        stats.source_size = sum(file_sizes.values())
        deleted_files = file_cache.get_deleted_files(all_files)
        return SyncPlan(
            tuple(all_files),
            file_sizes,
            tuple(changed_files),
            tuple(deleted_files),
            computed_hashes,
            stats,
            initial_apply_required=not self._synced,
        )

    def _validate_sizes(self, files: list[Path], source_path: Path) -> dict[Path, int]:
        """Validate file sizes against configured limits.

        Args:
            files: List of file paths to validate.
            source_path: Base path for relative path display in error messages.

        Returns:
            Dict mapping file paths to their sizes (for reuse in other methods).

        Raises:
            FileSizeError: If any file or total size exceeds limits.
        """
        max_file_size = self.config.sync.max_file_size_mb
        max_total_size = self.config.sync.max_size_mb

        total_size = 0
        file_sizes: dict[Path, int] = {}
        for file_path in files:
            try:
                size = file_path.stat().st_size
                file_sizes[file_path] = size
                total_size += size

                # Check individual file size
                if max_file_size is not None:
                    size_mb = size / (1024 * 1024)
                    if size_mb > max_file_size:
                        # Use os.path.relpath for safer relative path computation
                        # (doesn't raise ValueError if paths are on different drives)
                        rel_path = os.path.relpath(file_path, source_path)
                        raise FileSizeError(
                            f"File '{rel_path}' ({size_mb:.1f}MB) "
                            f"exceeds limit ({max_file_size}MB)"
                        )
            except OSError:
                pass  # Skip files that can't be read

        # Check total size
        if max_total_size is not None:
            total_size_mb = total_size / (1024 * 1024)
            if total_size_mb > max_total_size:
                raise FileSizeError(
                    f"Project size ({total_size_mb:.1f}MB) exceeds limit "
                    f"({max_total_size}MB)\n"
                    "Consider adding exclude patterns in pyproject.toml "
                    "[tool.jupyter-databricks-kernel.sync]"
                )

        return file_sizes

    def _create_zip(self, files: Sequence[Path] | None = None) -> bytes:
        """Create a zip archive of the source directory.

        Args:
            files: Optional sequence of file paths to include. If None, uses os.walk
                to discover files (for backward compatibility).

        Returns:
            The zip file contents as bytes.
        """
        source_path = self._get_source_path()
        zip_buffer = io.BytesIO()

        with zipfile.ZipFile(
            zip_buffer,
            "w",
            zipfile.ZIP_DEFLATED,
            compresslevel=self.config.sync.compression_level,
        ) as zf:
            if files is not None:
                # Use pre-computed file list (avoids duplicate os.walk)
                for file_path in files:
                    if file_path.is_file():
                        arcname = file_path.relative_to(source_path)
                        zf.write(file_path, arcname)
            else:
                # Fallback: discover files via os.walk
                for root, dirs, filenames in os.walk(source_path):
                    root_path = Path(root)

                    # Filter out excluded directories
                    dirs[:] = [
                        d
                        for d in dirs
                        if not self._should_exclude(root_path / d, source_path)
                    ]

                    for filename in filenames:
                        file_path = root_path / filename
                        if file_path.is_file() and not self._should_exclude(
                            file_path, source_path
                        ):
                            arcname = file_path.relative_to(source_path)
                            zf.write(file_path, arcname)

        return zip_buffer.getvalue()

    @staticmethod
    def _format_size(size_bytes: int) -> str:
        """Format file size in human-readable format.

        Args:
            size_bytes: Size in bytes.

        Returns:
            Formatted size string (e.g., "1 KB", "2.5 MB").
        """
        if size_bytes < 1024:
            return f"{size_bytes} B"
        elif size_bytes < 1024 * 1024:
            kb = size_bytes / 1024
            return f"{kb:.0f} KB" if kb.is_integer() else f"{kb:.1f} KB"
        else:
            mb = size_bytes / (1024 * 1024)
            return f"{mb:.0f} MB" if mb.is_integer() else f"{mb:.1f} MB"

    def sync(
        self,
        on_progress: SyncProgressCallback | None = None,
        executor: DatabricksExecutor | None = None,
        plan: SyncPlan | None = None,
        *,
        commit: bool = True,
    ) -> SyncStats:
        """Synchronize files to Databricks cluster.

        Args:
            on_progress: Optional callback for progress updates.
            executor: Optional DatabricksExecutor for sharing execution context.

        Returns:
            Sync statistics including changed files, sizes, and duration.

        Raises:
            FileSizeError: If file size limits are exceeded.
        """
        from datetime import timedelta

        from databricks.sdk.service import compute

        start_time = time.perf_counter()

        if plan is None:
            plan = self.create_sync_plan(on_progress=on_progress)
        if plan is None:
            # Direct sync historically ignored ``sync.enabled``. Keep that
            # compatibility while sync_and_setup() owns the disabled/no-op gate.
            plan = self._build_sync_plan(on_progress=on_progress)
        all_files = plan.all_files
        stats = plan.stats
        total_files = len(all_files)

        if on_progress:
            on_progress(f"Creating archive ({total_files} files)...")

        # Create zip archive (reuse file list to avoid duplicate os.walk)
        archive_start = time.perf_counter()
        zip_data = self._create_zip(all_files)
        stats.archive_creation_duration = time.perf_counter() - archive_start
        stats.archive_size = len(zip_data)

        if on_progress:
            on_progress(f"Uploading ({self._format_size(len(zip_data))})...")

        # Upload via Command API (chunked Base64 transfer)
        client = self._ensure_client()

        num_chunks = count_command_api_base64_chunks(len(zip_data))
        stats.chunk_count = num_chunks

        # Use executor's context if provided, otherwise create minimal execution context
        context_setup_start = time.perf_counter()
        context_id: str | None
        if executor and executor.context_id:
            context_id = executor.context_id
        elif self._command_context_id is None:
            response = client.command_execution.create(
                cluster_id=self.config.cluster_id,
                language=compute.Language.PYTHON,
            ).result()
            stats.remote_calls += 1
            self._command_context_id = response.id if response else None
            context_id = self._command_context_id
        else:
            context_id = self._command_context_id

        if context_id is None:
            raise RuntimeError("Failed to create or retrieve execution context")
        self._transfer_context_id = context_id

        # Create target directory on cluster with UID fallback
        target_dir = f"/tmp/jupyter_databricks_kernel_{self.session_id}"
        mkdir_code = f"""
import os
target_dir = "{target_dir}"
try:
    os.makedirs(target_dir, mode=0o700, exist_ok=True)
    probe = os.path.join(target_dir, '.probe')
    with open(probe, 'w') as f:
        f.write('ok')
    os.remove(probe)
except PermissionError:
    target_dir = f"{{target_dir}}_{{os.getuid()}}"
    os.makedirs(target_dir, mode=0o700, exist_ok=True)
print(target_dir)
"""
        result = client.command_execution.execute(
            cluster_id=self.config.cluster_id,
            context_id=context_id,
            language=compute.Language.PYTHON,
            command=mkdir_code,
        ).result(timeout=timedelta(minutes=5))
        stats.remote_calls += 1

        if result and result.results and result.results.cause:
            raise RuntimeError(f"Failed to create directory: {result.results.cause}")
        if result and result.status != compute.CommandStatus.FINISHED:
            raise RuntimeError(f"Failed to create directory: status={result.status}")

        # Get actual directory path from result
        # (may have UID suffix if permission error occurred)
        actual_dir = (
            result.results.data.strip()
            if result and result.results and result.results.data
            else target_dir
        )
        # Validate actual_dir format to prevent path traversal
        if not re.match(r"^/tmp/jupyter_databricks_kernel_[a-zA-Z0-9_-]+$", actual_dir):
            raise ValueError(f"Invalid directory path from cluster: {actual_dir}")
        cluster_zip_path = f"{actual_dir}/project.zip"
        self._cluster_zip_path = cluster_zip_path
        stats.context_setup_duration = time.perf_counter() - context_setup_start

        # Send chunks via Command API — decode directly on cluster.
        transfer_start = time.perf_counter()
        for i, chunk_b64 in enumerate(iter_command_api_base64_chunks(zip_data)):
            mode = "wb" if i == 0 else "ab"
            code = build_command_api_chunk_write_command(
                cluster_zip_path, chunk_b64, mode
            )
            result = client.command_execution.execute(
                cluster_id=self.config.cluster_id,
                context_id=context_id,
                language=compute.Language.PYTHON,
                command=code,
            ).result(timeout=timedelta(minutes=5))
            stats.remote_calls += 1

            if result and result.results and result.results.cause:
                raise RuntimeError(
                    f"Chunk {i + 1}/{num_chunks} failed: {result.results.cause}"
                )
            if result and result.status != compute.CommandStatus.FINISHED:
                raise RuntimeError(
                    f"Chunk {i + 1}/{num_chunks} transfer failed: "
                    f"status={result.status}"
                )

            if on_progress:
                on_progress(f"Transferred chunk {i + 1}/{num_chunks}...")
        stats.transfer_duration = time.perf_counter() - transfer_start

        if commit:
            self._commit_sync_plan(plan)

        # Calculate upload duration and set path. sync_duration remains as a
        # backward-compatible alias for the total duration of the returned
        # operation; for sync(), the operation is upload-only.
        stats.upload_duration = time.perf_counter() - start_time
        stats.total_duration = stats.upload_duration
        stats.sync_duration = stats.total_duration
        stats.cluster_zip_path = cluster_zip_path

        # Log statistics
        logger.info(
            "Sync upload complete: %d changed (%s), %d deleted, %d skipped, "
            "%s archive, %d chunks, %d remote calls, %.1fs",
            stats.changed_files,
            self._format_size(stats.changed_size),
            stats.deleted_files,
            stats.skipped_files,
            self._format_size(stats.archive_size),
            stats.chunk_count,
            stats.remote_calls,
            stats.upload_duration,
        )
        logger.debug(
            "Sync upload diagnostics: discovery=%.3fs change_detection=%.3fs "
            "archive_creation=%.3fs context_setup=%.3fs transfer=%.3fs "
            "source_size=%s archive_size=%s mode=%s",
            stats.discovery_duration,
            stats.change_detection_duration,
            stats.archive_creation_duration,
            stats.context_setup_duration,
            stats.transfer_duration,
            self._format_size(stats.source_size),
            self._format_size(stats.archive_size),
            stats.mode,
        )

        return stats

    def _commit_sync_plan(self, plan: SyncPlan) -> None:
        """Record success only after the caller's required remote work succeeds."""
        file_cache = self._get_file_cache()
        # Remove deleted files from cache
        plan.stats.deleted_files = len(plan.deleted_files)
        for rel_path in plan.deleted_files:
            file_cache.remove(rel_path)

        # Update cache (reuse computed hashes to avoid recomputation)
        file_cache.update(plan.all_files, plan.computed_hashes)
        file_cache.save()
        self._synced = True

    def get_setup_code(self, cluster_zip_path: str) -> str:
        """Generate setup code to run on the remote cluster.

        This code extracts the zip file and adds the directory to sys.path.

        Args:
            cluster_zip_path: The cluster path where the zip was uploaded.

        Returns:
            Python code to execute on the remote cluster.
        """
        steps = self.get_setup_steps(cluster_zip_path)
        return "\n".join(code for _, code in steps)

    def sync_and_setup(
        self,
        executor: DatabricksExecutor,
        on_progress: SyncProgressCallback | None = None,
        execute_setup: Callable[[str, str], Any] | None = None,
    ) -> SyncStats | None:
        """Synchronize project files and prepare their remote execution path.

        Returns ``None`` when synchronization is not needed.  Callers may
        provide ``execute_setup`` to add presentation-specific progress while
        sharing the same upload, extraction, working-directory, and sys.path
        setup lifecycle.
        """
        start_time = time.perf_counter()
        plan = self.create_sync_plan(on_progress=on_progress)
        if plan is None or not plan.requires_apply:
            return None

        if executor.context_id is None:
            context_setup_start = time.perf_counter()
            executor.create_context()
            initial_context_setup_duration = time.perf_counter() - context_setup_start
        else:
            initial_context_setup_duration = 0.0

        stats = self.sync(
            on_progress=on_progress, executor=executor, plan=plan, commit=False
        )
        if initial_context_setup_duration:
            stats.context_setup_duration += initial_context_setup_duration
            stats.remote_calls += 1
        for description, code in self.get_setup_steps(stats.cluster_zip_path):
            setup_start = time.perf_counter()
            result = (
                execute_setup(description, code)
                if execute_setup is not None
                else executor.execute(code, allow_reconnect=False)
            )
            setup_duration = time.perf_counter() - setup_start
            stats.remote_calls += 1
            if description == "Configuring paths":
                stats.path_setup_duration += setup_duration
            else:
                stats.remote_apply_duration += setup_duration
            if result.status != "ok":
                raise SetupError(description, result.error)
        self._commit_sync_plan(plan)
        stats.total_duration = time.perf_counter() - start_time
        stats.sync_duration = stats.total_duration
        logger.info(
            "Sync setup complete: remote_apply=%.3fs path_setup=%.3fs "
            "%d remote calls, %.1fs total",
            stats.remote_apply_duration,
            stats.path_setup_duration,
            stats.remote_calls,
            stats.total_duration,
        )
        logger.debug(
            "Sync setup diagnostics: remote_apply=%.3fs path_setup=%.3fs "
            "remote_calls=%d",
            stats.remote_apply_duration,
            stats.path_setup_duration,
            stats.remote_calls,
        )
        return stats

    def get_setup_steps(self, cluster_zip_path: str) -> list[tuple[str, str]]:
        """Generate setup steps to run on the remote cluster.

        Each step is a tuple of (description, code) that can be executed
        individually for progress tracking.

        Args:
            cluster_zip_path: The cluster path where the zip was uploaded.

        Returns:
            List of (description, code) tuples.
        """
        # Check if custom workspace_extract_dir is configured
        if self.config.sync.workspace_extract_dir:
            workspace_extract_dir = self._normalize_extract_dir(
                self.config.sync.workspace_extract_dir
            )
            # Check the normalized path so "/tmp/./Workspace/x" cannot slip past.
            if is_workspace_mount_path(workspace_extract_dir):
                raise ValueError(
                    "workspace_extract_dir must not use /Workspace. "
                    "Use the default /tmp/jupyter_databricks_kernel-<uid>/"
                    "<project>-<hash>/ extraction path or another driver-local path."
                )
            # Use custom path directly without fallback
            return self._build_setup_steps(
                repr(workspace_extract_dir), cluster_zip_path, copy_zip=True
            )

        from pathlib import Path

        project_root = self.config.base_path if self.config.base_path else Path.cwd()
        project = self._sanitize_path_component(project_root.name)
        project_hash = get_project_hash(project_root)
        # The uid is read on the driver, so each user gets a private parent
        # and one user's directory cannot block another user's kernel.
        dir_expr = (
            '"/tmp/jupyter_databricks_kernel-" + str(os.getuid()) + "/" + '
            + repr(f"{project}-{project_hash}")
        )

        return self._build_setup_steps(dir_expr, cluster_zip_path, copy_zip=False)

    @staticmethod
    def _normalize_extract_dir(path: str) -> str:
        """Validate and normalize a configured extraction directory.

        The path is deleted and recreated on the driver, so it must not depend
        on the driver's working directory (which changes after setup).

        Raises:
            ValueError: If the path has control characters, is not absolute,
                has a ``..`` component, or is ``/`` or a top-level directory.
        """
        if any(ord(char) < 32 or ord(char) == 127 for char in path):
            raise ValueError(
                "workspace_extract_dir must not contain control characters "
                "such as newlines."
            )
        if not posixpath.isabs(path):
            raise ValueError("workspace_extract_dir must be an absolute path.")
        if ".." in path.split("/"):
            raise ValueError("workspace_extract_dir must not contain '..' components.")
        # posixpath keeps a leading "//", but Linux treats it as "/".
        normalized = "/" + posixpath.normpath(path).lstrip("/")
        if len(normalized.split("/")) < 3:
            raise ValueError(
                "workspace_extract_dir must be a dedicated directory at least "
                "two levels deep (for example /tmp/my_extract), not '/' or a "
                "top-level directory such as /tmp, /usr or /home."
            )
        return normalized

    @staticmethod
    def _build_setup_steps(
        dir_expr: str, cluster_zip_path: str, *, copy_zip: bool
    ) -> list[tuple[str, str]]:
        """Build the remote setup steps for an extraction directory.

        Paths are embedded with ``repr()`` so quotes, backslashes and other
        characters cannot break out of the string literal. Every step
        re-checks the extraction directory before it writes to it, so a swap
        between steps is refused.

        Args:
            dir_expr: Python expression for the driver-local extraction
                directory: ``repr()`` of a normalized path, or the default
                expression that adds the driver's uid.
            cluster_zip_path: The cluster path where the zip was uploaded.
            copy_zip: Copy the zip into the extraction directory first (the
                custom-directory flow) instead of extracting it in place.
        """
        dir_literal = dir_expr
        zip_literal = repr(cluster_zip_path)
        helpers = EXTRACT_DIR_HELPERS_CODE
        drop_helpers = "del _jdk_check_parent, _jdk_check_leaf"

        steps = [
            (
                "Preparing directory",
                f"""
import sys
import zipfile
import os
import shutil

_extract_dir = {dir_literal}
_cluster_zip_path = {zip_literal}

{helpers}
_jdk_parent = os.path.dirname(os.path.abspath(_extract_dir))
if not os.path.lexists(_jdk_parent):
    os.makedirs(_jdk_parent, mode=0o700, exist_ok=True)
_jdk_check_parent(_jdk_parent)
if os.path.lexists(_extract_dir):
    _jdk_check_leaf(_extract_dir, False)
    shutil.rmtree(_extract_dir)
os.mkdir(_extract_dir, 0o700)
_jdk_check_leaf(_extract_dir, True, False)
os.close(
    os.open(
        _extract_dir + "/{EXTRACT_DIR_MARKER}",
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
        0o600,
    )
)
_jdk_check_leaf(_extract_dir, True)
{drop_helpers}
del _jdk_parent
""",
            )
        ]
        if copy_zip:
            steps += [
                (
                    "Copying from cluster",
                    f"""
_extract_dir = {dir_literal}
_cluster_zip_path = {zip_literal}

{helpers}
_jdk_check_leaf(_extract_dir, True)
{drop_helpers}
_local_zip = _extract_dir + "/project.zip"
shutil.copy(_cluster_zip_path, _local_zip)
""",
                ),
                (
                    "Extracting files",
                    f"""
_extract_dir = {dir_literal}

{helpers}
_jdk_check_leaf(_extract_dir, True)
{drop_helpers}
_local_zip = _extract_dir + "/project.zip"
with zipfile.ZipFile(_local_zip, 'r') as zf:
    zf.extractall(_extract_dir)
os.remove(_local_zip)
""",
                ),
            ]
            leftovers = "_extract_dir, _cluster_zip_path, _local_zip"
        else:
            steps.append(
                (
                    "Extracting files",
                    f"""
_extract_dir = {dir_literal}
_cluster_zip_path = {zip_literal}

{helpers}
_jdk_check_leaf(_extract_dir, True)
{drop_helpers}
with zipfile.ZipFile(_cluster_zip_path, 'r') as zf:
    zf.extractall(_extract_dir)
""",
                )
            )
            leftovers = "_extract_dir, _cluster_zip_path"
        steps.append(
            (
                "Configuring paths",
                f"""
_extract_dir = {dir_literal}

{helpers}
_jdk_check_leaf(_extract_dir, True)
{drop_helpers}
if _extract_dir not in sys.path:
    sys.path.insert(0, _extract_dir)
os.chdir(_extract_dir)
del {leftovers}
""",
            )
        )
        return steps

    def cleanup(self) -> None:
        """Remove the driver-local transfer archive and owned command context."""
        if self._cluster_zip_path and self._transfer_context_id:
            try:
                from datetime import timedelta

                from databricks.sdk.service import compute

                client = self._ensure_client()
                client.command_execution.execute(
                    cluster_id=self.config.cluster_id,
                    context_id=self._transfer_context_id,
                    language=compute.Language.PYTHON,
                    command=build_command_api_archive_cleanup_command(
                        self._cluster_zip_path
                    ),
                ).result(timeout=timedelta(minutes=5))
            except Exception as e:
                logger.debug("Transfer archive cleanup error (ignored): %s", e)
            finally:
                self._cluster_zip_path = None
                self._transfer_context_id = None

        # Clean up self-managed command execution context
        if self._command_context_id and self.config.cluster_id:
            try:
                client = self._ensure_client()
                client.command_execution.destroy(
                    cluster_id=self.config.cluster_id,
                    context_id=self._command_context_id,
                )
            except Exception as e:
                logger.debug("Context cleanup error (ignored): %s", e)
            self._command_context_id = None
