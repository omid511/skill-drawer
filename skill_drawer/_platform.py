"""Cross-platform stdlib helpers for Linux (Debian/RHEL/Arch), macOS, and Windows."""

from __future__ import annotations

from contextlib import contextmanager
import errno
import os
from pathlib import Path
import stat
import sys

IS_WINDOWS = sys.platform == "win32"
IS_MACOS = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")
HAS_POSIX_PERMS = not IS_WINDOWS and hasattr(os, "geteuid")
HAS_DIR_FD = (
    not IS_WINDOWS
    and os.open in getattr(os, "supports_dir_fd", set())
    and hasattr(os, "O_DIRECTORY")
    and hasattr(os, "O_NOFOLLOW")
)

if not IS_WINDOWS:
    import fcntl
else:  # pragma: no cover - exercised on Windows CI
    import msvcrt


def safe_umask(mask: int = 0o077) -> None:
    """Restrict default file permissions on POSIX; no-op on Windows."""
    if HAS_POSIX_PERMS:
        os.umask(mask)


def safe_chmod(path: Path, mode: int) -> None:
    """Apply POSIX permission bits; no-op on Windows where NTFS ACLs govern."""
    if HAS_POSIX_PERMS:
        path.chmod(mode)


def is_private_stat(info: os.stat_result) -> bool:
    """Verify user ownership and non-group/world-accessible bits on POSIX."""
    if not HAS_POSIX_PERMS:
        return True
    return info.st_uid == os.geteuid() and not (stat.S_IMODE(info.st_mode) & 0o077)


def is_trusted_system_owner(info: os.stat_result) -> bool:
    """Verify a system runtime path is not group/world-writable and has a trusted owner."""
    if not HAS_POSIX_PERMS:
        return True
    if info.st_mode & 0o022:
        return False
    if info.st_uid == 0:
        return True
    # macOS Homebrew installs under /opt/homebrew or /usr/local owned by the local user.
    if IS_MACOS and info.st_uid == os.geteuid():
        return True
    return False


def config_home() -> Path:
    """Return the user config root, honoring XDG_CONFIG_HOME on all platforms."""
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg and Path(xdg).is_absolute():
        return Path(xdg)
    if IS_WINDOWS:
        appdata = os.environ.get("APPDATA")
        if appdata and Path(appdata).is_absolute():
            return Path(appdata)
    return Path.home() / ".config"


def state_home() -> Path:
    """Return the user state root, honoring XDG_STATE_HOME on all platforms."""
    xdg = os.environ.get("XDG_STATE_HOME")
    if xdg and Path(xdg).is_absolute():
        return Path(xdg)
    if IS_WINDOWS:
        local = os.environ.get("LOCALAPPDATA")
        if local and Path(local).is_absolute():
            return Path(local)
    return Path.home() / ".local" / "state"


def data_home() -> Path:
    """Return the user data root, honoring XDG_DATA_HOME on all platforms."""
    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg and Path(xdg).is_absolute():
        return Path(xdg)
    if IS_WINDOWS:
        local = os.environ.get("LOCALAPPDATA")
        if local and Path(local).is_absolute():
            return Path(local)
    return Path.home() / ".local" / "share"


_LINK_REPARSE_TAGS = frozenset({
    getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C),
    getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003),
})


def _is_link(info: os.stat_result) -> bool:
    """True for symlinks, and for NTFS junctions/symlinks on Windows."""
    if stat.S_ISLNK(info.st_mode):
        return True
    return IS_WINDOWS and getattr(info, "st_reparse_tag", 0) in _LINK_REPARSE_TAGS


def is_trusted_system_link(path: Path, info: os.stat_result | None = None) -> bool:
    """Accept root-owned links directly under the filesystem root.

    macOS serves temp and config trees through ``/var -> /private/var``,
    ``/tmp -> /private/tmp`` and ``/etc -> /private/etc``; image-based Linux
    distributions do the same with ``/home``. Only root can create these, and
    nothing in this package or its tests writes to ``/``, so they cannot be
    planted by the user. Every deeper link stays rejected.
    """
    if not HAS_POSIX_PERMS:
        return False
    path = Path(path)
    if path.parent != Path(path.anchor) or path == path.parent:
        return False
    if info is None:
        try:
            info = os.lstat(path)
        except OSError:
            return False
    return stat.S_ISLNK(info.st_mode) and info.st_uid == 0


def _walk_links(path: Path) -> tuple[Path, Path | None]:
    """Return (system-canonical absolute path, first user-controlled link or None)."""
    absolute = Path(path).absolute()
    if ".." in absolute.parts:
        return absolute, absolute
    current = Path(absolute.anchor)
    parts = absolute.parts[1:]
    for index, part in enumerate(parts):
        candidate = current / part
        try:
            info = os.lstat(candidate)
        except (FileNotFoundError, NotADirectoryError):
            return candidate.joinpath(*parts[index + 1:]), None
        if is_trusted_system_link(candidate, info):
            current = Path(os.path.realpath(candidate))
            continue
        if _is_link(info):
            return candidate.joinpath(*parts[index + 1:]), candidate
        current = candidate
    return current, None


def linked_component(path: Path) -> Path | None:
    """Return the first user-controlled link (or parent traversal) in ``path``.

    Unlike ``path.resolve() != path.absolute()``, this ignores aliases that are
    not links (Windows 8.3 short names such as ``RUNNER~1``) and trusted
    root-level system links (macOS ``/var``), while still catching every
    symlink or junction a user could plant inside a managed tree.
    """
    return _walk_links(path)[1]


def is_linked(path: Path) -> bool:
    """True if any component of ``path`` is a user-controlled link or ``..``."""
    return linked_component(path) is not None


def system_canonical(path: Path) -> Path:
    """Absolute path with only trusted system links (and Windows 8.3 names) expanded."""
    canonical, link = _walk_links(path)
    if IS_WINDOWS and link is None:
        return Path(os.path.realpath(canonical))
    return canonical


def open_regular_nofollow(path: Path):
    """Open a regular file without following symlinks; returns (binary_stream, st_mode)."""
    if not IS_WINDOWS and hasattr(os, "O_NOFOLLOW"):
        flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(path, flags)
        try:
            mode = os.fstat(fd).st_mode
            if not stat.S_ISREG(mode):
                raise ValueError(f"not a regular file: {path}")
            return os.fdopen(fd, "rb"), mode
        except BaseException:
            os.close(fd)
            raise
    # Windows fallback: reject symlinks/reparse points and verify containment before open.
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise ValueError(f"not a regular file: {path}")
    if is_linked(path):
        raise ValueError(f"linked file path: {path}")
    stream = path.open("rb")
    try:
        finfo = os.fstat(stream.fileno())
        if not stat.S_ISREG(finfo.st_mode):
            raise ValueError(f"not a regular file: {path}")
        return stream, finfo.st_mode
    except BaseException:
        stream.close()
        raise


def assert_no_symlink_ancestors(path: Path) -> Path:
    """Verify no path component from root to path is a symlink (used on non-dir_fd platforms)."""
    absolute = Path(path).absolute()
    if ".." in absolute.parts:
        raise OSError("parent traversal")
    canonical, link = _walk_links(absolute)
    if link is not None:
        raise OSError(f"symlink in path: {link}")
    os.lstat(canonical)  # preserve FileNotFoundError for missing paths
    return absolute


@contextmanager
def file_lock(path: Path, *, nonblocking: bool = True, mode: str = "a"):
    """Acquire an exclusive lock on a non-symlink lockfile across POSIX and Windows."""
    if not IS_WINDOWS:
        flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        if nonblocking:
            flags |= getattr(os, "O_NONBLOCK", 0)
        fd = os.open(path, flags, 0o600)
        with os.fdopen(fd, mode) as lock:
            lock_flags = fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0)
            fcntl.flock(lock, lock_flags)
            yield lock
        return

    # Windows fallback via msvcrt.locking on byte 0.
    if path.exists() and path.is_symlink():
        raise OSError(errno.ELOOP, "symlink lock file", str(path))
    with path.open("a+b") as lock:
        lock.seek(0, os.SEEK_END)
        if lock.tell() == 0:
            lock.write(b"\0")
            lock.flush()
        lock.seek(0)
        flag = msvcrt.LK_NBLCK if nonblocking else msvcrt.LK_LOCK
        try:
            msvcrt.locking(lock.fileno(), flag, 1)
        except OSError as exc:
            if nonblocking and exc.errno in (errno.EACCES, errno.EDEADLK):
                raise BlockingIOError(exc.errno, exc.strerror, str(path)) from exc
            raise
        try:
            yield lock
        finally:
            try:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
