"""Stand-in for the drop to a service account that cannot read the installation."""
from __future__ import annotations

import importlib.abc
import sys


class Unreadable(importlib.abc.MetaPathFinder):
    """Refuses every module that is not loaded yet and would have to be read from a file."""

    def find_spec(self, name, path, target=None):
        for finder in sys.meta_path:
            if finder is self:
                continue
            find = getattr(finder, "find_spec", None)
            spec = find(name, path, target) if find else None
            if spec is not None:
                if spec.origin in ("built-in", "frozen"):
                    return None
                raise ImportError("not readable by the service account after the drop: " + name)
        return None


def drop(account):
    """Replaces operator_isolation.drop_for_good: from here on, importing a file fails."""
    sys.meta_path.insert(0, Unreadable())
