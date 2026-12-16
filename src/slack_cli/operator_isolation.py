"""Run work on untrusted archive bytes in a child that has given up root for good.

Dropping only the effective IDs, as server_import._as_user does, keeps the real and saved
user ID at 0, so code that goes wrong in such a process (an archive parser, an image
decoder, a downloaded client) can take root back. The child here replaces all three IDs
and the supplementary groups, proves that root cannot be regained, and answers over a pipe
with JSON only: the parent never unpickles or executes anything it receives.
"""
from __future__ import annotations

import contextlib
import importlib
import json
import os
from pathlib import Path
import pkgutil
import select
import signal
import threading
import time
import zipfile

from .build_info import runtime_identity
from .migration_common import MigrationError, require
from .operator_interrupts import INTERRUPTS, Interrupted

# A cancelled native job is acknowledged within a minute; the rest is margin.
GRACE = 90
MAX_DESCRIPTOR = 1 << 16
EXCEPTIONS = {cls.__name__: cls for cls in (
    ValueError, OSError, RuntimeError, KeyError, TypeError, FileNotFoundError,
    PermissionError, TimeoutError, ConnectionError, zipfile.BadZipFile)}


def drop_for_good(account):
    """Give up every root ID and group, then prove they cannot be taken back."""
    require(account.pw_uid > 0 and account.pw_gid > 0, "service_account_is_privileged")
    os.setgroups([])
    os.setresgid(account.pw_gid, account.pw_gid, account.pw_gid)
    os.setresuid(account.pw_uid, account.pw_uid, account.pw_uid)
    complete = (os.getresuid() == (account.pw_uid,) * 3
                and os.getresgid() == (account.pw_gid,) * 3 and os.getgroups() == [])
    require(complete, "privilege_drop_incomplete")
    try:
        os.setuid(0)
    except PermissionError:
        return
    raise MigrationError("privilege_drop_reversible")


# Standard-library modules that Python itself imports only when a call first needs them:
# the unpackers behind tarfile and zipfile, the codecs behind every host name and ZIP member name, the readers
# behind package resources, the TLS and HTTP layers behind a download or an API call.
LAZY_STDLIB = (
    "gzip", "bz2", "lzma", "zlib", "tarfile", "zipfile", "ssl", "http.client",
    "urllib.request", "urllib.parse", "importlib.readers", "importlib.resources",
    "importlib.metadata", "encodings.idna", "encodings.cp437", "encodings.latin_1",
    "unicodedata", "stringprep",
)


def preload():
    """Load, while still root, everything the worker could otherwise first import after the drop.

    The installation (the interpreter's library and the site-packages of the operator who
    installed it) is normally readable by that operator only, and the worker becomes the
    service account. A module first imported there is not found at all, so the preview, the
    client download and the import would die with ModuleNotFoundError. The package's own
    modules, the lazy standard-library pieces, Pillow's plugins and the build identity are
    therefore all loaded here and inherited by the worker.
    """
    for name in LAZY_STDLIB:
        with contextlib.suppress(ImportError):
            importlib.import_module(name)
    for module in pkgutil.iter_modules(importlib.import_module(__package__).__path__):
        if module.name != "__main__":
            with contextlib.suppress(ImportError):
                importlib.import_module(__package__ + "." + module.name)
    runtime_identity()
    with contextlib.suppress(ImportError):
        from PIL import Image, MpoImagePlugin  # noqa: F401
        Image.preinit()


def _plain(value):
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (set, frozenset)):
        return sorted(value, key=str)
    return str(value)


def _say(stream, value):
    stream.write(json.dumps(value, default=_plain) + "\n")
    stream.flush()


def _describe(error):
    if isinstance(error, MigrationError):
        return {"kind": "migration", "code": error.code, "details": error.details}
    if isinstance(error, Interrupted):
        return {"kind": "interrupted"}
    return {"kind": "other", "type": type(error).__name__, "message": str(error)}


def _rebuild(described):
    kind = described["kind"]
    if kind == "migration":
        return MigrationError(described["code"], **described["details"])
    if kind == "interrupted":
        return Interrupted(Interrupted.code)
    cls = EXCEPTIONS.get(described["type"])
    if cls is None:
        return RuntimeError(described["type"] + ": " + described["message"])
    return cls(described["message"])


def _close_inherited(keep):
    """The service lock and the staging directories must not stay open in the worker."""
    start = 3
    for descriptor in sorted(keep):
        os.closerange(start, descriptor)
        start = max(start, descriptor + 1)
    os.closerange(start, MAX_DESCRIPTOR)


def _child(account, job, reader, channel):
    """The worker. Never returns into the parent's frames: their cleanup is not its own."""
    code, stream = 1, None
    try:
        # TERM from the parent stops the job once, so a native job is cancelled properly.
        INTERRUPTS.reset()
        INTERRUPTS.armed = True
        os.close(reader)
        stream = os.fdopen(channel, "w", encoding="utf-8")
        _close_inherited({channel})
        os.setsid()
        os.chdir("/")
        drop_for_good(account)
        _say(stream, {"result": job(lambda event: _say(stream, {"progress": event}))})
        code = 0
    except BaseException as error:
        if stream is not None:
            with contextlib.suppress(BaseException):
                _say(stream, {"error": _describe(error)})
    finally:
        os._exit(code)


class _Messages:
    """Complete JSON lines from the worker, however the pipe chunks them."""

    def __init__(self, descriptor):
        self.descriptor, self.buffer, self.closed = descriptor, b"", False
        self.poller = select.poll()  # poll, not select: no limit on the descriptor's number
        self.poller.register(descriptor, select.POLLIN)

    def read(self, timeout=None):
        wait = None if timeout is None else int(timeout * 1000)
        if self.closed or not self.poller.poll(wait):
            return []
        data = os.read(self.descriptor, 1 << 16)
        if not data:
            self.closed = True
            return []
        *lines, self.buffer = (self.buffer + data).split(b"\n")
        return [json.loads(line) for line in lines if line]


def _forward(progress, event):
    """A progress sink that fails (a closed console) is dropped, never fatal."""
    if progress is None:
        return None
    try:
        progress(event)
    except Exception:
        return None
    return progress


def _deliver(message, progress, outcome):
    if "progress" in message:
        return _forward(progress, message["progress"])
    outcome.update(message)
    return progress


def _end(pid, messages, progress, outcome):
    """Stop the worker of an interrupted run: ask first, then insist, and reap it."""
    progress = _forward(progress, {
        "stage": "interrupt", "status": "running",
        "message": "Stopping: waiting for a running Mattermost import to be cancelled and acknowledged"})
    with contextlib.suppress(OSError):
        os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + GRACE
    while os.waitpid(pid, os.WNOHANG)[0] == 0:
        if time.monotonic() >= deadline:
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
            return
        if messages.closed:
            time.sleep(0.1)
        for message in messages.read(0.2):
            progress = _deliver(message, progress, outcome)


def _answer(outcome, exit_code):
    if "result" in outcome:
        return outcome["result"]
    if "error" in outcome:
        raise _rebuild(outcome["error"])
    raise MigrationError("isolated_worker_failed", exit_code=exit_code)


def _collect(pid, descriptor, progress):
    messages, outcome = _Messages(descriptor), {}
    try:
        with INTERRUPTS.waiting():
            while not messages.closed:
                for message in messages.read():
                    progress = _deliver(message, progress, outcome)
    except BaseException as interrupt:
        _end(pid, messages, progress, outcome)
        if outcome.get("error", {}).get("kind") == "migration":
            raise _rebuild(outcome["error"]) from interrupt  # why it stopped, e.g. a cancel that failed
        raise
    finally:
        os.close(descriptor)
    return _answer(outcome, os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]))


def isolated(account, job, progress=None):
    """Run job(report) in a child that has given up root for good; return its JSON result.

    The job's progress events are delivered to `progress` in this process, and an error it
    raises is raised here again (a MigrationError keeps its code and details). An interrupt
    here stops the child the same way, so a running native job is cancelled before it ends.
    """
    require(threading.active_count() == 1, "server_import_requires_dedicated_process")
    preload()
    INTERRUPTS.deliver_pending()
    reader, writer = os.pipe()
    pid = os.fork()
    if pid == 0:
        _child(account, job, reader, writer)
    os.close(writer)
    return _collect(pid, reader, progress)
