"""Small shared migration primitives; exceptions never contain message bodies."""

from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

# Mattermost's maximum post message length, counted in characters.
NATIVE_POST_LIMIT = 16383


class MigrationError(ValueError):
    def __init__(self, code, **details):
        self.code, self.details = code, details
        friendly = {
            "offline_group_requires_server": "This group exceeds Mattermost's eight-person native group limit. Use import or server-import to preview a private channel with the exact original members.",
            "server_operator_root_required": "Run sudo slack-cli server-import ARCHIVE on the managed ChatApp server; ordinary exports need no administrator privileges.",
            "server_import_busy": "Another operator import is using ChatApp. Wait for its receipt and service restoration before retrying.",
            "operator_archive_changed": "The source archive changed during staging or validation. Copy a stable archive and retry.",
            "operator_staging_disk_headroom": "There is not enough free space in the private server runtime directory to stage this archive.",
            "operator_runtime_directory_unsafe": "The operator runtime directory has unexpected ownership or permissions. Repair it through the server's normal administration workflow.",
            "operator_lock_unsafe": "The operator service lock has unexpected ownership or permissions. Repair it through the server's normal administration workflow.",
            "managed_chatapp_required": "Run this command on the managed ChatApp server, where its local socket and configuration are available.",
            "mattermost_system_admin_required": "Sign in as a Mattermost system administrator, or give the archive to the managed server operator.",
            "native_upload_limit": "This archive exceeds the public upload limit. Use the managed server-import command for the private maintenance import.",
            "operator_credential_pipe_required": "Use server-import --ssh-host from the computer where you signed in. It forwards your selected profile privately; no token copying is needed.",
            "operator_origin_mismatch": "The connected Mattermost profile does not match this server's declared public address.",
            "operator_remote_failed": "The server command did not finish successfully. Review the private progress log and server receipt before retrying; the borrowed login remains connected.",
            "operator_remote_timeout": "The SSH command reached its wait limit. The server may still be restoring ChatApp; inspect its receipt before retrying.",
            "operator_ssh_required": "Install the platform's OpenSSH client to use this optional operator route.",
            "mmctl_version_not_pinned": "Update slack-cli for this Mattermost server version; an unverified native client will not be downloaded.",
        }
        super().__init__(code + (": " + friendly[code] if code in friendly else ""))


def require(condition, code, **details):
    if not condition:
        raise MigrationError(code, **details)


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def private_directory(path):
    path = Path(path).expanduser()
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    require(not path.is_symlink(), "private_directory_symlink")
    if os.name != "nt":
        path.chmod(0o700)
    return path


def save_json(path, value):
    path = Path(path)
    private_directory(path.parent)
    fd, name = tempfile.mkstemp(prefix="." + path.name, dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(canonical(value) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def timestamp(value):
    require(
        isinstance(value, str) and re.fullmatch(r"[0-9]{10,12}\.[0-9]{1,6}", value),
        "invalid_slack_timestamp",
    )
    seconds, fraction = value.split(".")
    micros = int(seconds) * 1_000_000 + int(fraction.ljust(6, "0"))
    return micros, micros // 1000


def native_emoji_name(name):
    require(isinstance(name, str), "invalid_reaction_name")
    match = re.fullmatch(r"([A-Za-z0-9_+\-]{1,64})(?:::skin-tone-([2-6]))?", name)
    require(match is not None, "invalid_reaction_name")
    base, tone = match.groups()
    if tone:
        base += (
            "_"
            + {
                "2": "light_skin_tone",
                "3": "medium_light_skin_tone",
                "4": "medium_skin_tone",
                "5": "medium_dark_skin_tone",
                "6": "dark_skin_tone",
            }[tone]
        )
    require(len(base) <= 64, "native_reaction_name_too_long")
    return base
