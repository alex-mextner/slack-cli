"""Recording stand-ins for the service-account identity handling of the operator import."""
from __future__ import annotations

from contextlib import contextmanager


class IdentityDrop:
    """Replaces server_import._as_user so tests can see which code runs as the service user."""

    def __init__(self):
        self.depth = 0
        self.accounts = []

    @contextmanager
    def __call__(self, account):
        # The real drop cannot nest: a second setgroups needs the privilege already given up.
        assert self.depth == 0, "the service-account drop must not nest"
        self.accounts.append(account)
        self.depth += 1
        try:
            yield
        finally:
            self.depth -= 1

    @property
    def dropped(self):
        return self.depth > 0


def in_process(account, job, progress=None):
    """Replaces server_import.isolated: the job runs here, with nothing to give up."""
    return job(progress or (lambda event: None))


class IsolatedWorker:
    """Like in_process, and records which code ran in the worker that gave up root for good."""

    def __init__(self):
        self.depth = 0
        self.accounts = []

    def __call__(self, account, job, progress=None):
        assert self.depth == 0, "the isolated worker must not nest"
        self.accounts.append(account)
        self.depth += 1
        try:
            return job(progress or (lambda event: None))
        finally:
            self.depth -= 1

    @property
    def dropped(self):
        return self.depth > 0
