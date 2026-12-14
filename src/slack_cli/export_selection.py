"""Explicit conversation selection without broadening the authorized export scope."""
from __future__ import annotations

import re

from .export_history import conversation_record


def canonical_channels(channels):
    if channels is None:
        return None
    if not isinstance(channels, (list, tuple, set, frozenset)) or not channels:
        raise ValueError("selected channels must be a nonempty collection of Slack IDs")
    if any(not isinstance(cid, str) or not re.fullmatch(r"[CDG][A-Z0-9]+", cid)
           for cid in channels):
        raise ValueError("selected channels must contain exact Slack conversation IDs")
    return sorted(set(channels))


def selected_record(api, cid, scope):
    raw = api.call("conversations.info", channel=cid).get("channel")
    if not isinstance(raw, dict) or raw.get("id") != cid:
        raise RuntimeError("Slack returned mismatched selected conversation metadata")
    record = conversation_record(raw, scope)
    if raw.get("is_file") is True:
        record["source_kind"] = "file_conversation"
    return record


def selected_inventory(api, state, scope, channels, progress):
    existing = {item["id"]: item for item in state.conversations()}
    if set(existing).difference(channels):
        raise RuntimeError("selected checkpoint contains an unrequested conversation")
    for index, cid in enumerate(channels, 1):
        progress.check()
        job = "inventory:" + cid
        if state.job(job).get("done"):
            if cid not in existing:
                raise RuntimeError("selected checkpoint is missing its conversation metadata")
            continue
        record = selected_record(api, cid, scope)
        with state.transaction():
            state.conversation(record)
            state.save_job(job, {"done": True})
        progress.emit("inventory", channel_id=cid, completed=index, total=len(channels))
    with state.transaction():
        state.save_job("inventory", {"done": True, "selected_channels": channels})
