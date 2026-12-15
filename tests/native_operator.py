"""Native CI proof of root-owned staging across the real service UID boundary."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from slack_cli import operator_staging
from slack_cli.migration_common import MigrationError
from slack_cli.server_import import _as_user

PAYLOAD = b"Synthetic immutable operator archive\x00\xff\n"


def _denied(operation, label):
    try:
        operation()
    except PermissionError:
        return
    raise AssertionError("The service identity could modify " + label)


def _service_permissions(account, staged, source, runtime):
    with _as_user(account):
        assert os.geteuid() == account.pw_uid and os.getegid() == account.pw_gid
        assert staged.path.read_bytes() == PAYLOAD
        _denied(source.read_bytes, "the private original source")
        _denied(lambda: staged.path.write_bytes(b"changed"), "the staged archive")
        _denied(staged.path.unlink, "the staged archive directory entry")
        _denied(lambda: (staged.directory / "service-created").write_bytes(b"changed"),
                "the staging directory")
        scratch = staged.directory / operator_staging.PREVIEW
        (scratch / "service-created").write_bytes(b"preview working file")
        assert (scratch / "service-created").read_bytes() == b"preview working file"
        _denied(lambda: staged.directory.rename(runtime / "service-renamed"),
                "the runtime directory")
        lock = runtime / "chatapp-import.lock"
        _denied(lambda: lock.write_bytes(b"changed"), "the service-wide lock")
        _denied(lock.unlink, "the service-wide lock directory entry")
    assert os.geteuid() == 0


def _lock_contends():
    try:
        with operator_staging.service_lock():
            raise AssertionError("A duplicate native maintenance lock was granted")
    except MigrationError as error:
        assert error.code == "server_import_busy"


def _staged_snapshot(source, account, runtime):
    with operator_staging.staged_archive(source, account, runtime) as staged:
        file_stat, directory_stat = staged.path.stat(), staged.directory.stat()
        assert file_stat.st_uid == 0 and file_stat.st_gid == account.pw_gid
        assert file_stat.st_mode & 0o777 == 0o440
        assert directory_stat.st_uid == 0 and directory_stat.st_gid == account.pw_gid
        assert directory_stat.st_mode & 0o777 == 0o710
        assert staged.sha256 == hashlib.sha256(PAYLOAD).hexdigest()
        _service_permissions(account, staged, source, runtime)
        source.unlink()
        source.write_bytes(b"Replacement original path after preview")
        source.chmod(0o600)
        with _as_user(account):
            assert staged.path.read_bytes() == PAYLOAD
        _lock_contends()
        directory = staged.directory
    assert not directory.exists(), "The root-owned staged snapshot was not cleaned up"


def verify_operator_staging(service_uid):
    assert os.geteuid() == 0, "The native staging proof must start as root"
    assert service_uid > 0, "The native service identity must be unprivileged"
    account = SimpleNamespace(pw_uid=service_uid, pw_gid=service_uid)
    with tempfile.TemporaryDirectory(prefix="slack-native-operator-") as temporary:
        root = Path(temporary)
        root.chmod(0o711)
        assert root.stat().st_uid == 0
        source = root / "private-source.zip"
        source.write_bytes(PAYLOAD)
        source.chmod(0o600)
        with patch.object(operator_staging, "RUNTIME", root / "runtime"):
            with operator_staging.service_lock() as runtime:
                lock = runtime / "chatapp-import.lock"
                lock_inode = lock.stat().st_ino
                assert lock.stat().st_uid == 0 and lock.stat().st_mode & 0o777 == 0o600
                _staged_snapshot(source, account, runtime)
            with operator_staging.service_lock():
                assert lock.stat().st_ino == lock_inode
    assert not root.exists(), "The synthetic root staging directory was not cleaned up"
    return {
        "status": "passed", "mode": "actual_root_to_service_uid",
        "service_uid": service_uid, "archive_owner_uid": 0, "archive_mode": "0440",
        "staged_archive_readable": True, "private_source_unreadable": True,
        "archive_and_parent_writes_denied": True, "lock_write_and_unlink_denied": True,
        "preview_scratch_writable_by_service": True,
        "source_path_replacement_preserved_snapshot": True,
        "duplicate_service_lock_denied": True, "stable_lock_reacquired": True,
        "temporary_staging_cleaned": True,
    }
