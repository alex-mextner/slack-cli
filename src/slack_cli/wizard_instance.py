"""Safely reopen a running local wizard belonging to the same private profile."""
from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from urllib.parse import urlsplit

from .auth_config import CALLBACK_PORT
from .auth_http import AuthError
from .wizard_security import same_secret

INSTANCE_FILE = "wizard-instance.json"
LOCAL_ORIGIN = f"http://localhost:{CALLBACK_PORT}"


def process_identity(pid):
    if type(pid) is not int or pid < 1:
        return None
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        started = stat.rsplit(")", 1)[1].split()[19]
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        return boot + ":" + started
    except (OSError, IndexError):
        pass
    try:
        result = subprocess.run(["ps", "-p", str(pid), "-o", "lstart="], capture_output=True,
                                text=True, timeout=2, check=False)
        return result.stdout.strip() if result.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def instance_identity(app):
    return {"pid": os.getpid(), "process_start": process_identity(os.getpid()),
            "nonce": app.instance_nonce, "profile_root": str(app.store.root.resolve())}


def save_instance(app):
    root = app.store.root
    if root.is_symlink():
        raise AuthError("The private profile directory must not be a symbolic link.")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    root.chmod(0o700)
    record = {**instance_identity(app), "origin": app.origin, "session_secret": app.secret,
              "created_at": time.time()}
    descriptor, temporary = tempfile.mkstemp(prefix=".wizard-instance-", dir=root)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(record, stream)
        os.replace(temporary, root / INSTANCE_FILE)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _read_instance(store):
    path = store.root / INSTANCE_FILE
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None
    try:
        stat = os.fstat(descriptor)
        if stat.st_uid != os.getuid() or stat.st_mode & 0o777 != 0o600 or stat.st_size > 8192:
            return None
        with os.fdopen(descriptor, "r", encoding="utf-8", closefd=False) as stream:
            record = json.load(stream)
        return record if isinstance(record, dict) else None
    except (OSError, ValueError):
        return None
    finally:
        os.close(descriptor)


def _valid_record(record, store, expected_origin):
    if not record or record.get("origin") != expected_origin:
        return False
    if record.get("profile_root") != str(store.root.resolve()):
        return False
    for name in ("nonce", "session_secret"):
        if re.fullmatch(r"[a-zA-Z0-9_-]{32,128}", str(record.get(name, ""))) is None:
            return False
    identity = process_identity(record.get("pid"))
    return bool(identity and identity == record.get("process_start"))


def probe_instance(record):
    parsed = urlsplit(record["origin"])
    connection = http.client.HTTPConnection("127.0.0.1", parsed.port, timeout=2)
    try:
        headers = {"Host": parsed.netloc, "Authorization": "Bearer " + record["session_secret"]}
        connection.request("GET", "/api/instance", headers=headers)
        response = connection.getresponse()
        body = response.read(8193)
        if response.status != 200 or len(body) > 8192:
            return None
        return json.loads(body)
    except (OSError, ValueError, http.client.HTTPException):
        return None
    finally:
        connection.close()


def existing_instance(store, *, expected_origin=LOCAL_ORIGIN, probe=probe_instance):
    record = _read_instance(store)
    if not _valid_record(record, store, expected_origin):
        return None
    actual = probe(record)
    if not isinstance(actual, dict):
        return None
    if any(actual.get(key) != record.get(key) for key in ("pid", "process_start", "profile_root")):
        return None
    if not same_secret(str(actual.get("nonce", "")), record["nonce"]):
        return None
    return record


def request_launch(record):
    parsed = urlsplit(record["origin"])
    connection = http.client.HTTPConnection("127.0.0.1", parsed.port, timeout=3)
    headers = {"Host": parsed.netloc, "Origin": record["origin"], "Content-Type": "application/json",
               "Authorization": "Bearer " + record["session_secret"]}
    try:
        connection.request("POST", "/api/launch", body="{}", headers=headers)
        response = connection.getresponse()
        body = response.read(8193)
        if response.status != 200 or len(body) > 8192:
            raise ValueError("launch refused")
        return json.loads(body)["launch_uri"]
    except (OSError, ValueError, KeyError, http.client.HTTPException) as exc:
        raise AuthError("The running migration window could not be reopened. Close it and run setup again.") from exc
    finally:
        connection.close()


def remove_instance(app):
    record = _read_instance(app.store)
    if record and same_secret(str(record.get("nonce", "")), app.instance_nonce):
        (app.store.root / INSTANCE_FILE).unlink(missing_ok=True)
