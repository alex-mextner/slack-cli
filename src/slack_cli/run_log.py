"""Private command journals containing stages and counts, never credentials."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time

from .wizard_jobs import public_value, safe_text


class RunLog:
    def __init__(self, command):
        self.command = command
        self.path = None
        self.last_progress = 0
        self.exit_code = 0
        self.stream = None

    def __enter__(self):
        descriptor, self.path = tempfile.mkstemp(prefix="slack-cli-", suffix=".log")
        os.fchmod(descriptor, 0o600)
        self.stream = os.fdopen(descriptor, "w", encoding="utf-8")
        self.event("start", command=self.command)
        print(f"[slack-cli] {self.command} · log: {self.path}", file=sys.stderr)
        return self

    def event(self, stage, **values):
        payload = public_value({"at": time.time(), "stage": stage, **values})
        self.stream.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self.stream.flush()

    def progress(self, event):
        allowed = ("stage", "status", "completed", "total", "messages", "bytes", "files",
                   "downloaded", "unavailable", "resumed", "retry_in_seconds")
        values = {key: event[key] for key in allowed if key in event}
        stage = values.pop("stage", "working")
        self.event(stage, **values)
        if time.monotonic() - self.last_progress >= 1 or event.get("status") == "done":
            label = safe_text(event.get("message") or stage)
            counts = f" {event['completed']}/{event['total']}" if event.get("total") else ""
            print(f"[slack-cli] {label}{counts}", file=sys.stderr)
            self.last_progress = time.monotonic()

    def __exit__(self, kind, exc, _traceback):
        if kind:
            self.exit_code = int(exc.code) if isinstance(exc, SystemExit) else 1
        try:
            self.event("finish", exit_code=self.exit_code)
            print(f"[slack-cli] finished ({self.exit_code}) · log: {self.path}", file=sys.stderr)
        finally:
            self.stream.close()
