"""Private installation ownership, locks, and diagnostic logging."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import stat
import tempfile
import time

MARKER = "# glide-slack-cli-managed-launcher"


def owned_root(root):
    marker = root / ".glide-install-root"
    if marker.is_file() and not marker.is_symlink():
        if marker.read_text().strip() == "glide-slack-cli":
            return True
    current, launcher = root / "current", root / "bin/slack-cli"
    if not current.is_symlink() or not launcher.is_file():
        return False
    if not str(current.readlink()).startswith("versions/"):
        return False
    return (current / ".glide-install-complete").is_file() and MARKER in launcher.read_text()[:4096]


def prepare_root(root):
    if not root.is_absolute() or root.is_symlink():
        raise ValueError("Choose an absolute installation directory that is not a symbolic link.")
    if root.exists():
        if not root.is_dir():
            raise ValueError("The installation path is not a directory.")
        if any(root.iterdir()) and not owned_root(root):
            raise ValueError("Choose an empty directory or an existing managed Glide Slack CLI installation.")
    current = root / "current"
    if current.exists() and not current.is_symlink():
        raise ValueError("The current installation path is not a managed link. Existing files were preserved.")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    root.chmod(0o700)
    marker = root / ".glide-install-root"
    if marker.is_symlink():
        raise ValueError("The installation marker must not be a symbolic link.")
    marker.write_text("glide-slack-cli\n")
    marker.chmod(0o600)


def _lock_members(lock):
    if lock.is_symlink() or not lock.is_dir() or lock.stat().st_uid != os.getuid():
        raise ValueError("The installation lock is not a private directory: " + str(lock))
    members = list(lock.iterdir())
    for path in members:
        if path.name not in {"pid", "owner.json"} or path.is_symlink() or not path.is_file():
            raise ValueError("The installation lock contains unexpected files: " + str(lock))
        if path.stat().st_uid != os.getuid():
            raise ValueError("The installation lock belongs to another user: " + str(lock))
    return members


def _matches_guard(lock, guard):
    try:
        with (lock / "owner.json").open() as stream:
            record = json.loads(stream.read(4096))
    except (OSError, ValueError):
        return False
    return isinstance(record, dict) and record.get("version") == 1 and (
        record.get("device"), record.get("inode")
    ) == (guard.st_dev, guard.st_ino)


def _check_legacy_lock(lock):
    try:
        pid = int((lock / "pid").read_text())
        if not 0 < pid < 2 ** 31:
            raise ValueError
    except (OSError, ValueError):
        if time.time() - lock.stat().st_mtime >= 30:
            return
        raise ValueError("Another installer is starting; retry in 30 seconds. Lock: " + str(lock)) from None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return
    except PermissionError:
        pass
    raise ValueError("Another installer is running, or its legacy owner cannot be verified. Lock: " + str(lock))


def _remove_stale_lock(lock, guard):
    members = _lock_members(lock)
    # Acquiring this same inode proves no current-format installer still owns it.
    if not _matches_guard(lock, guard):
        _check_legacy_lock(lock)
    for path in members:
        path.unlink()
    lock.rmdir()


@contextmanager
def _installation_guard(root):
    path = root / ".install.lock"
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError("The installation lock must be a private regular file: " + str(path))
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("Another installer is running; retry after it finishes. Lock: " + str(path)) from None
        yield info
    finally:
        # Keep the stable inode. Unlinking it could let two future holders lock different files.
        os.close(descriptor)


def _write_lock_owner(lock, guard):
    record = {"version": 1, "pid": os.getpid(), "device": guard.st_dev, "inode": guard.st_ino}
    descriptor = os.open(lock / "owner.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        json.dump(record, stream)
        stream.flush()
        os.fsync(stream.fileno())
    descriptor = os.open(lock / "pid", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        stream.write(str(os.getpid()) + "\n")


@contextmanager
def installation_lock(root):
    with _installation_guard(root) as guard:
        lock = root / ".install-lock"
        try:
            lock.mkdir(mode=0o700)
        except FileExistsError:
            _remove_stale_lock(lock, guard)
            lock.mkdir(mode=0o700)
        try:
            _write_lock_owner(lock, guard)
            yield
        finally:
            for path in _lock_members(lock):
                path.unlink()
            lock.rmdir()


def open_log(path=None):
    if path is None:
        descriptor, filename = tempfile.mkstemp(prefix="slack-cli-install-", suffix=".log")
        return Path(filename), os.fdopen(descriptor, "a", encoding="utf-8")
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW)
    info = os.fstat(descriptor)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
        os.close(descriptor)
        raise ValueError("The bootstrap log must be a private regular file owned by this user.")
    return path, os.fdopen(descriptor, "a", encoding="utf-8")
