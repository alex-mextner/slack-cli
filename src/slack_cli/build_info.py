"""Public source identity embedded into portable release wheels."""
from __future__ import annotations

from functools import cache
from importlib.resources import files
import json

from .http_common import installed_version


@cache
def _identity():
    result = {"version": installed_version()}
    try:
        raw = files("slack_cli").joinpath("assets").joinpath("build-info.json").read_text()
        if len(raw) > 8192:
            return json.dumps(result)
        data = json.loads(raw)
        if isinstance(data, dict):
            for key in ("source_commit", "source_snapshot_sha256", "source_dirty"):
                if key in data:
                    result[key] = data[key]
    except (OSError, ValueError):
        pass
    return json.dumps(result)


def runtime_identity():
    """The build identity, read from the installation once per process.

    A worker that has dropped to a service account cannot read the installation again,
    so the first call is made before it drops (operator_isolation.preload).
    """
    return json.loads(_identity())
