"""A recording stand-in for the service-account identity drop of the operator import."""
from __future__ import annotations

from contextlib import contextmanager


class IdentityDrop:
    """Replaces server_import._as_user so tests can see which code runs unprivileged."""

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
