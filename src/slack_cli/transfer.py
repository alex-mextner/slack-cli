"""Private archive handoff over explicitly selected, existing SSH credentials."""
from __future__ import annotations

import json
import os
from pathlib import Path, PurePosixPath
import queue
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import zipfile

from .migration_common import digest_file
from .build_info import runtime_identity
from .operator_command import server_import_command
from .transfer_protocol import RECEIVER_SCRIPT

MAX_REPLY = 8192
MAX_ARCHIVE_BYTES = 1024 ** 4
# The receiver hashes the whole file before it answers (an existing file before "ready", a new
# one after the upload), so the wait grows with the archive: a base for the connection and the
# round trip plus the time to read it at a rate a server is assumed to beat.
HASH_BYTES_PER_SECOND = 20 * 1024 * 1024
FIRST_REPLY_SECONDS = 45
FINAL_REPLY_SECONDS = 120
VERIFY_WAITS = 2  # the final check is waited for twice before the transfer is reported as slow


def reply_timeout(base, size):
    return base + size / HASH_BYTES_PER_SECOND


class TransferError(RuntimeError):
    def __init__(self, message, *, code="transfer_failed"):
        super().__init__(message)
        self.code = code


class TransferTimeout(TransferError):
    """No answer in time. `uploaded` means the whole archive had been sent: it is not lost."""

    def __init__(self, message, *, uploaded=False):
        super().__init__(message, code="transfer_timeout")
        self.uploaded = uploaded


def _ssh_port(value):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise TransferError("Enter a valid SSH port.")
    text = str(value).strip()
    if not text:
        return None
    if re.fullmatch(r"[0-9]{1,5}", text) is None or not 1 <= int(text) <= 65535:
        raise TransferError("Enter a valid SSH port.")
    return int(text)


def destination(host, user, port, directory):
    if not isinstance(host, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:\-]{0,252}", host) is None:
        raise TransferError("Choose an existing SSH host name or configured alias.")
    if user and (not isinstance(user, str) or re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}", user) is None):
        raise TransferError("Enter the existing SSH account name.")
    port = _ssh_port(port)
    if not isinstance(directory, str) or not directory.startswith("/") or any(c in directory for c in "\r\n\0"):
        raise TransferError("Choose an absolute private directory on the server.")
    if any(part in (".", "..") for part in directory.split("/")):
        raise TransferError("Use the direct private directory path without dot segments.")
    return {"host": host, "user": user or "", "port": port, "directory": str(PurePosixPath(directory))}


def ssh_prefix(target):
    result = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
              "-o", "ForwardAgent=no", "-o", "ClearAllForwardings=yes", "-o", "PermitLocalCommand=no",
              "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3"]
    if target["port"] is not None:
        result.extend(("-p", str(target["port"])))
    if target["user"]:
        result.extend(("-l", target["user"]))
    result.append(target["host"])
    return result


def receiver_command(target, filename, size, sha256):
    remote = shlex.join(["sh", "-c", RECEIVER_SCRIPT, "slack-cli-receive",
                         target["directory"], filename, str(size), sha256])
    return [*ssh_prefix(target), remote]


def _late(uploaded):
    if uploaded:
        return TransferTimeout(
            "The archive was uploaded in full and the server is still checking it. The upload "
            "was not discarded: run the transfer again in a few minutes and a complete archive "
            "is recognised as already there.", uploaded=True)
    return TransferTimeout("The server did not confirm the archive transfer in time.")


def _await_line(received, timeout, waits, uploaded):
    for _ in range(waits):
        try:
            return received.get(timeout=timeout)
        except queue.Empty:
            continue
    raise _late(uploaded) from None


def _decoded(raw):
    if not raw or len(raw) > MAX_REPLY:
        raise TransferError("The SSH receiver did not return a valid transfer receipt.")
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise TransferError("The SSH session returned an unexpected response.") from exc
    if not isinstance(value, dict):
        raise TransferError("The SSH session returned an unexpected response.")
    if value.get("status") == "error":
        code = str(value.get("code", "receiver_failed"))
        if re.fullmatch(r"[a-z_]{1,64}", code) is None:
            code = "receiver_failed"
        raise TransferError("Private server handoff was not completed: " + code, code=code)
    return value


def _reply(process, *, timeout=120, waits=1, uploaded=False):
    received = queue.Queue(maxsize=1)

    def read():
        try:
            received.put(process.stdout.readline(MAX_REPLY + 1))
        except OSError:
            received.put(b"")

    threading.Thread(target=read, name="slack-cli-transfer-reply", daemon=True).start()
    return _decoded(_await_line(received, timeout, waits, uploaded))


def _notify(progress, stage, **values):
    if progress:
        progress({"stage": stage, **values})


def _stream(archive, process, progress):
    size = archive.stat().st_size
    completed = 0
    last = 0.0
    with archive.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            process.stdin.write(block)
            completed += len(block)
            if time.monotonic() - last > 0.25:
                _notify(progress, "handoff", completed=completed, total=size, bytes=completed,
                        message="Uploading private archive through the selected SSH account")
                last = time.monotonic()
    process.stdin.close()
    _notify(progress, "handoff_verify", completed=size, total=size,
            message="Checking the received archive's size and SHA256")
    return _reply(process, timeout=reply_timeout(FINAL_REPLY_SECONDS, size), waits=VERIFY_WAITS, uploaded=True)


def _cancel_watch(process, cancelled, finished):
    if cancelled is None:
        return
    while not finished.wait(0.25):
        if cancelled.is_set() and process.poll() is None:
            process.terminate()
            return


def _stop_process(process):
    if process.stdin and not process.stdin.closed:
        try:
            process.stdin.close()
        except OSError:
            pass
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
    if process.stdout:
        process.stdout.close()


def _exchange(archive, command, progress, cancel):
    descriptor, diagnostic = tempfile.mkstemp(prefix="slack-cli-ssh-", suffix=".log")
    finished = threading.Event()
    with os.fdopen(descriptor, "wb") as errors:
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors)
        watcher = threading.Thread(target=_cancel_watch, args=(process, cancel, finished), daemon=True)
        watcher.start()
        kept = False  # a finished upload is left to the server to publish, never torn down
        try:
            reply = _reply(process, timeout=reply_timeout(FIRST_REPLY_SECONDS, archive.stat().st_size))
            if reply.get("status") == "ready":
                reply = _stream(archive, process, progress)
            if process.wait(timeout=15) != 0:
                raise TransferError("SSH transfer failed. Check your existing credentials and known_hosts. Log: " + diagnostic)
            return reply, diagnostic
        except TransferError as exc:
            kept = getattr(exc, "uploaded", False)
            raise TransferError(str(exc) + " Log: " + diagnostic, code=exc.code) from exc
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise TransferError("SSH transfer interrupted. No completed archive was overwritten. Log: " + diagnostic) from exc
        finally:
            finished.set()
            if not kept:
                _stop_process(process)


def _receipt(archive, target, reply, sha256, size, team, diagnostic):
    if reply.get("status") not in ("verified", "already_present"):
        raise TransferError("The server did not confirm a completed private archive.")
    if reply.get("sha256") != sha256 or reply.get("bytes") != size:
        raise TransferError("The transfer receipt does not match the selected archive.")
    remote_path = str(PurePosixPath(target["directory"]) / ("slack-archive-" + sha256 + ".zip"))
    # server-import refuses to run unless it is root, as every other emitted command says.
    command = server_import_command(remote_path, team)
    return {"status": "transferred", "archive": str(archive), "sha256": sha256, "bytes": size,
            "tool": runtime_identity(),
            "destination": target, "remote_archive": remote_path, "already_present": reply["status"] == "already_present",
            "server_command": command, "server_execute_command": command + " --execute --plan-digest DIGEST_FROM_THE_PREVIEW",
            "operator_ssh_command": shlex.join([*ssh_prefix(target), command]),
            "requires_operator": True, "ssh_log": diagnostic}


def transfer_archive(archive, *, host, directory, user="", port=None, team="glide-vc", progress=None, cancel=None):
    archive = Path(archive).expanduser().absolute()
    target = destination(host, user, port, directory)
    if not shutil.which("ssh"):
        raise TransferError("OpenSSH is required for this optional transfer route.")
    if not archive.is_file() or not zipfile.is_zipfile(archive):
        raise TransferError("Choose a completed local ZIP archive.")
    size = archive.stat().st_size
    if not 0 < size <= MAX_ARCHIVE_BYTES:
        raise TransferError("The selected archive has an unsupported size.")
    if re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,63}", team) is None:
        raise TransferError("Enter the Mattermost team's URL name.")
    sha256 = digest_file(archive)
    _notify(progress, "handoff_connect", message="Connecting with existing SSH credentials and known_hosts")
    command = receiver_command(target, "slack-archive-" + sha256 + ".zip", size, sha256)
    reply, diagnostic = _exchange(archive, command, progress, cancel)
    if digest_file(archive) != sha256:
        raise TransferError("The selected archive changed during transfer; inspect the receipt before continuing.")
    result = _receipt(archive, target, reply, sha256, size, team, diagnostic)
    _notify(progress, "handoff_complete", status="done", completed=size, total=size,
            message="Private archive received and verified; server import has not been started")
    return result
