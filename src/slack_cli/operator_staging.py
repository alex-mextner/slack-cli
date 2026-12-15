"""One service-wide lock and an immutable operator-owned source snapshot."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import os
from pathlib import Path
import shutil
import stat
import tempfile

from .migration_common import MigrationError, require

RUNTIME = Path("/run/glide-slack-cli")
HEADROOM = 64 * 1024 * 1024
PREVIEW = "preview"


def _owned_directory(descriptor):
    value = os.fstat(descriptor)
    require(stat.S_ISDIR(value.st_mode) and value.st_uid == os.geteuid()
            and not value.st_mode & 0o022, "operator_runtime_directory_unsafe")


@contextmanager
def _runtime_directory():
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(RUNTIME.parent, flags)
    descriptor = None
    try:
        _owned_directory(parent)
        try:
            os.mkdir(RUNTIME.name, 0o711, dir_fd=parent)
        except FileExistsError:
            pass
        descriptor = os.open(RUNTIME.name, flags, dir_fd=parent)
        _owned_directory(descriptor)
        os.fchmod(descriptor, 0o711)
        yield descriptor
    finally:
        if descriptor is not None:
            os.close(descriptor)
        os.close(parent)


@contextmanager
def service_lock():
    with _runtime_directory() as directory:
        descriptor = os.open("chatapp-import.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                             0o600, dir_fd=directory)
        try:
            value = os.fstat(descriptor)
            require(stat.S_ISREG(value.st_mode) and value.st_uid == os.geteuid()
                    and value.st_nlink == 1 and not value.st_mode & 0o077,
                    "operator_lock_unsafe")
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise MigrationError("server_import_busy") from None
            try:
                yield RUNTIME
            finally:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


def _identity(value):
    return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)


def _copy_archive(source, target, account):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(Path(source).expanduser(), flags), "rb") as original:
        before = os.fstat(original.fileno())
        require(stat.S_ISREG(before.st_mode) and before.st_size > 0,
                "operator_archive_not_regular")
        require(shutil.disk_usage(target.parent).free > before.st_size + HEADROOM,
                "operator_staging_disk_headroom")
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        digest, size = hashlib.sha256(), 0
        with os.fdopen(descriptor, "wb") as copied:
            for block in iter(lambda: original.read(1024 * 1024), b""):
                size += len(block)
                require(size <= before.st_size, "operator_archive_changed")
                copied.write(block)
                digest.update(block)
            require(size == before.st_size and _identity(before) == _identity(os.fstat(original.fileno())),
                    "operator_archive_changed")
            copied.flush()
            os.fsync(copied.fileno())
            os.fchown(copied.fileno(), -1, account.pw_gid)
            os.fchmod(copied.fileno(), 0o440)
        return digest.hexdigest()


@dataclass(frozen=True)
class StagedArchive:
    path: Path
    directory: Path
    sha256: str


@contextmanager
def staged_archive(source, account, runtime):
    directory = Path(tempfile.mkdtemp(prefix="archive-", dir=runtime))
    try:
        target = directory / "source.zip"
        digest = _copy_archive(source, target, account)
        os.chown(directory, -1, account.pw_gid)
        os.chmod(directory, 0o710)
        # The service account parses the untrusted archive during preview; it may write
        # only this scratch directory, never the staged bytes or their directory.
        preview = directory / PREVIEW
        preview.mkdir(mode=0o700)
        os.chown(preview, account.pw_uid, account.pw_gid)
        yield StagedArchive(target, directory, digest)
    finally:
        shutil.rmtree(directory)
