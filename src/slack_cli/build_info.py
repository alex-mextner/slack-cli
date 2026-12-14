"""Public source identity embedded into portable release wheels."""
from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version
from importlib.resources import files
import json


def runtime_identity():
    try:
        installed = version("glide-slack-cli")
    except PackageNotFoundError:
        installed = "source"
    result = {"version": installed}
    try:
        raw = files("slack_cli").joinpath("assets").joinpath("build-info.json").read_text()
        if len(raw) > 8192:
            return result
        data = json.loads(raw)
        if isinstance(data, dict):
            for key in ("source_commit", "source_snapshot_sha256", "source_dirty"):
                if key in data:
                    result[key] = data[key]
    except (OSError, ValueError):
        pass
    return result
