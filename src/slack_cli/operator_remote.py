"""Run the managed operator command through explicitly selected existing SSH access."""
from __future__ import annotations

import json
import os
from pathlib import PurePosixPath
import re
import selectors
import shlex
import shutil
import subprocess
import time

from .migration_common import require, reviewed_plan_digest, MigrationError
from .mm_api import MAINTENANCE_WAIT, Mattermost
from .operator_credentials import encode_credential
from .transfer import destination, ssh_prefix, _stop_process
from .wizard_jobs import safe_text, public_value

MAX_OUTPUT = 8 * 1024 * 1024
MAX_DIAGNOSTIC = 32768
# The client waits longer than the longest wait of the maintenance import it started, plus the
# backup before it and the restore after it; giving up earlier would report a timeout for a
# server that is still working and lose its receipt.
OPERATOR_TIMEOUT = MAINTENANCE_WAIT + 3600
REMOTE_LAUNCH = r"""if [ "$(id -u)" != 0 ]; then
    printf '%s\n' 'slack-cli: the managed server import runs as root and this route cannot use sudo. Connect with --ssh-user root, or run the printed sudo command on the server itself.' >&2
    exit 126
fi
if command -v slack-cli >/dev/null 2>&1; then exec slack-cli "$@"; fi
if [ -x "$HOME/.local/bin/slack-cli" ]; then exec "$HOME/.local/bin/slack-cli" "$@"; fi
printf '%s\n' 'slack-cli: install the portable bundle for this SSH account, or select --remote-executable.' >&2
exit 127
"""


def _remote_path(value):
    text = str(value)
    require(text.startswith("/") and not any(c in text for c in "\r\n\0"),
            "operator_remote_path_required")
    require(not any(part in (".", "..") for part in text.split("/")),
            "operator_remote_path_required")
    return str(PurePosixPath(text))


def _adoption_argument(value):
    """What follows --confirm-channel-adoption on the server: all, or Mattermost channel IDs."""
    if value == "all":
        return value
    ids = isinstance(value, (list, tuple)) and value and all(
        isinstance(item, str) and re.fullmatch(r"[a-z0-9]{26}", item) for item in value)
    require(ids, "invalid_channel_adoption")
    return ",".join(value)


def remote_command(archive, *, host, user="", port=None, team="glide-vc", execute=False,
                   executable="slack-cli", identity_map=None, state_dir=None,
                   allow_missing_attachments=False, expected_plan_digest=None,
                   confirm_identity_matches=False, confirm_private_additions=False,
                   confirm_channel_adoption=None):
    archive = _remote_path(archive)
    target = destination(host, user, port, str(PurePosixPath(archive).parent))
    require(executable == "slack-cli" or _remote_path(executable) == executable,
            "operator_remote_executable_invalid")
    require(re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,63}", team), "invalid_team_name")
    arguments = [executable, "server-import", archive, "--oauth-stdin", "--team", team]
    for flag, value in (("--identities", identity_map), ("--state-dir", state_dir)):
        if value is not None:
            arguments.extend((flag, _remote_path(value)))
    if execute:
        arguments.append("--execute")
        if expected_plan_digest is not None:
            arguments.extend(("--plan-digest", reviewed_plan_digest(expected_plan_digest)))
        if confirm_identity_matches:
            arguments.append("--confirm-identity-matches")
        if confirm_private_additions:
            arguments.append("--confirm-private-channel-additions")
        if confirm_channel_adoption:
            arguments.extend(("--confirm-channel-adoption", _adoption_argument(confirm_channel_adoption)))
    if allow_missing_attachments:
        arguments.append("--allow-missing-attachments")
    if executable == "slack-cli":
        arguments = ["sh", "-c", REMOTE_LAUNCH, "slack-cli-server", *arguments[1:]]
    return [*ssh_prefix(target), shlex.join(arguments)]


def _progress(progress, raw, token):
    text = raw.decode("utf-8", errors="replace").replace(token, "[redacted]")
    if progress and text.strip():
        progress({"stage": "server_import", "message": safe_text(text.strip())})


def _diagnostic(buffer, chunk, progress, token):
    buffer.extend(chunk)
    require(len(buffer) <= MAX_DIAGNOSTIC, "operator_remote_diagnostic_limit")
    while b"\n" in buffer:
        line, _, rest = buffer.partition(b"\n")
        buffer[:] = rest
        _progress(progress, line, token)


def _collect(process, progress, token, timeout):
    output, diagnostic = bytearray(), bytearray()
    deadline = time.monotonic() + timeout
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ, "output")
        selector.register(process.stderr, selectors.EVENT_READ, "diagnostic")
        while selector.get_map():
            require(time.monotonic() < deadline, "operator_remote_timeout")
            for key, _ in selector.select(timeout=0.5):
                chunk = os.read(key.fileobj.fileno(), 16384)
                if not chunk:
                    selector.unregister(key.fileobj)
                elif key.data == "output":
                    output.extend(chunk)
                    require(len(output) <= MAX_OUTPUT, "operator_remote_output_limit")
                else:
                    _diagnostic(diagnostic, chunk, progress, token)
    _progress(progress, diagnostic, token)
    return bytes(output).replace(token.encode(), b"[redacted]")


def _exchange(command, packet, progress, token, timeout):
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE)
    try:
        process.stdin.write(packet)
        process.stdin.flush()
        process.stdin.close()
        content = _collect(process, progress, token, timeout)
        status = process.wait(timeout=5)
        require(status == 0, "operator_remote_failed", exit_code=status)
        try:
            value = json.loads(content)
        except (ValueError, TypeError):
            raise MigrationError("operator_remote_receipt_invalid") from None
        require(isinstance(value, dict), "operator_remote_receipt_invalid")
        return public_value(value)
    finally:
        _stop_process(process)
        if process.stderr:
            process.stderr.close()


def _verify_profile(credential):
    client = Mattermost(credential["origin"], credential["access_token"])
    try:
        user = client.me()
        require(user.get("id") == credential["user_id"], "managed_owner_identity_mismatch")
        require(not user.get("delete_at") and "system_admin" in user.get("roles", "").split(),
                "mattermost_system_admin_required")
    finally:
        client.token = None


def import_remote(archive, *, credential, host, user="", port=None, team="glide-vc",
                  execute=False, executable="slack-cli", identity_map=None, state_dir=None,
                  allow_missing_attachments=False, expected_plan_digest=None,
                  confirm_identity_matches=False, confirm_private_additions=False, confirm_channel_adoption=None,
                  progress=None, timeout=OPERATOR_TIMEOUT):
    require(shutil.which("ssh"), "operator_ssh_required")
    packet = bytearray(encode_credential(credential))
    try:
        _verify_profile(credential)
        command = remote_command(
            archive, host=host, user=user, port=port, team=team, execute=execute,
            executable=executable, identity_map=identity_map, state_dir=state_dir,
            allow_missing_attachments=allow_missing_attachments,
            expected_plan_digest=expected_plan_digest,
            confirm_identity_matches=confirm_identity_matches,
            confirm_private_additions=confirm_private_additions,
            confirm_channel_adoption=confirm_channel_adoption)
        if progress:
            progress({"stage": "server_import",
                      "message": "Connecting to the selected server with your current administrator login"})
        return _exchange(command, packet, progress, credential["access_token"], timeout)
    finally:
        packet[:] = b"\0" * len(packet)
