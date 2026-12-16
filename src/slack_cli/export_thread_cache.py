"""Reuse history-complete thread records without another Slack page walk."""
from __future__ import annotations

import hashlib
import json

from .export_records import encode, timestamp_key

CACHE_SOURCE = "history_cache"


def _history_complete(state, channel):
    job = state.job("history:" + channel)
    if job.get("done") is not True or job.get("cursor") or job.get("unavailable"):
        return False
    row = state.connection.execute(
        "SELECT data FROM conversations WHERE id=?", (channel,)).fetchone()
    return row is not None and json.loads(row[0]).get("export_status") == "complete"


def _unresolved_source(state, channel, root_ts):
    keys = (
        "conversation_unavailable:" + channel,
        "history_limited_by_slack:history:" + channel,
        "history_limited_by_slack:thread:" + channel + ":" + root_ts,
        "thread_incomplete:" + channel + "/" + root_ts,
        "thread_unavailable:" + channel + "/" + root_ts,
    )
    return state.connection.execute(
        "SELECT 1 FROM issues WHERE key IN (?,?,?,?,?) LIMIT 1", keys).fetchone() is not None


def _raw_record(row, channel, parent):
    record = json.loads(row["data"])
    raw = record.get("slack_raw")
    is_reply = parent is not None
    if not isinstance(raw, dict):
        return None
    normalized = (
        row["channel"] == channel and row["parent"] == parent
        and row["is_reply"] == int(is_reply)
        and record.get("channel_id") == channel and record.get("ts") == row["ts"]
        and record.get("thread_ts") == parent
        and record.get("is_thread_reply") is is_reply
    )
    expected_parents = (parent,) if is_reply else (None, row["ts"])
    source = (raw.get("ts") == row["ts"] and raw.get("thread_ts") in expected_parents
              and raw.get("channel") in (None, channel))
    return raw if normalized and source else None


def _root_bounds(row, channel, root_ts, cutoff):
    if row is None or row["ts"] != root_ts:
        return None
    raw = _raw_record(row, channel, None)
    if raw is None:
        return None
    expected, latest = raw.get("reply_count"), raw.get("latest_reply")
    if type(expected) is not int or expected <= 0:
        return None
    if not timestamp_key(root_ts) < timestamp_key(latest) <= timestamp_key(cutoff):
        return None
    return expected, latest


def _child_keys(state, channel, root_ts, cutoff):
    rows = state.connection.execute(
        "SELECT channel,ts,parent,is_reply,data FROM messages WHERE channel=? AND parent=?",
        (channel, root_ts))
    keys, seen = [], set()
    lower, upper = timestamp_key(root_ts), timestamp_key(cutoff)
    for row in rows:
        if _raw_record(row, channel, root_ts) is None:
            return None
        key = timestamp_key(row["ts"])
        if not lower < key <= upper or key in seen:
            return None
        seen.add(key)
        keys.append(row["ts"])
    return sorted(keys, key=timestamp_key)


def _coverage(state, channel, root_ts, cutoff):
    if state.get_meta("cutoff") != cutoff or not _history_complete(state, channel):
        return None
    if _unresolved_source(state, channel, root_ts):
        return None
    row = state.connection.execute(
        "SELECT channel,ts,parent,is_reply,data FROM messages WHERE channel=? AND ts=?",
        (channel, root_ts)).fetchone()
    bounds = _root_bounds(row, channel, root_ts, cutoff)
    if bounds is None:
        return None
    expected, latest = bounds
    keys = _child_keys(state, channel, root_ts, cutoff)
    if not keys or len(keys) != expected or keys[-1] != latest:
        return None
    return {"version": 1, "cutoff": cutoff, "reply_count": expected,
            "latest_reply": latest,
            "reply_keys_sha256": hashlib.sha256(encode(keys).encode()).hexdigest()}


def _checked_coverage(state, channel, root_ts, cutoff):
    try:
        return _coverage(state, channel, root_ts, cutoff)
    except (KeyError, TypeError, ValueError, AttributeError):
        # Ambiguous stored metadata must take the normal API path.
        return None


def reuse_complete_thread(state, job, channel, root_ts, cutoff):
    position = state.job(job)
    cached = position.get("completed_via") == CACHE_SOURCE
    if position and not cached:
        return False
    coverage = _checked_coverage(state, channel, root_ts, cutoff)
    if cached:
        consistent = (
            position.get("done") is True and not position.get("cursor")
            and not position.get("unavailable") and coverage is not None
            and position.get("coverage") == coverage
        )
        if not consistent:
            state.reset_job(job)
            with state.transaction():
                state.queue_job(job)
        return consistent
    if coverage is None:
        return False
    with state.transaction():
        state.save_job(job, {"done": True, "cursor": "", "completed_via": CACHE_SOURCE,
                             "coverage": coverage})
    return True
