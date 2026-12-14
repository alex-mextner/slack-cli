"""Private installation ownership, locks, and diagnostic logging."""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import stat
import tempfile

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


def _remove_stale_lock(lock):
    if lock.is_symlink() or not lock.is_dir():
        raise ValueError("The installation lock is not a private directory.")
    pid_file = lock / "pid"
    try:
        pid = int(pid_file.read_text())
        if pid <= 0:
            raise ValueError
    except (OSError, ValueError):
        raise ValueError("Another installer is starting; retry after it finishes.") from None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        pid_file.unlink()
        lock.rmdir()
        return
    except PermissionError:
        pass
    raise ValueError("Another installer is running; retry after it finishes.")


@contextmanager
def installation_lock(root):
    lock = root / ".install-lock"
    try:
        lock.mkdir(mode=0o700)
    except FileExistsError:
        _remove_stale_lock(lock)
        lock.mkdir(mode=0o700)
    try:
        (lock / "pid").write_text(str(os.getpid()) + "\n")
        yield
    finally:
        (lock / "pid").unlink(missing_ok=True)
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
