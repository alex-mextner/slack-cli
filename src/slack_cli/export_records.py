"""Loss-aware canonical records; raw source observations remain in the archive."""
from __future__ import annotations

import json
import re

from .slack_identity import SYSTEM_USER, user_kind

SOURCE_ID = re.compile(r"[A-Z][A-Z0-9]+")
TIMESTAMP = re.compile(r"[0-9]+\.[0-9]{6}")
USER_MENTION = re.compile(r"<@([UW][A-Z0-9]+)(?:\|[^>]*)?>")


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def valid_timestamp(value):
    if not isinstance(value, str) or not TIMESTAMP.fullmatch(value):
        raise ValueError("invalid source timestamp")
    return value


def timestamp_key(value):
    valid_timestamp(value)
    whole, fraction = value.split(".")
    return int(whole), int(fraction)


def reactions(rows):
    result = []
    for row in rows or []:
        name = row.get("name")
        count = row.get("count")
        users = sorted(set(row.get("users") or []))
        if not isinstance(name, str) or not isinstance(count, int) or count < len(users):
            raise ValueError("malformed Slack reaction")
        result.append({"name": name, "count": count, "users": users,
                       "actors_complete": count == len(users)})
    return result


def file_reference(row):
    fid = row.get("id")
    if not isinstance(fid, str) or not re.fullmatch(r"F[A-Z0-9]+", fid):
        raise ValueError("file reference has no stable Slack file ID")
    return {"id": fid, "name": row.get("name") or row.get("title") or fid,
            "mimetype": row.get("mimetype"), "size": row.get("size"),
            "size_rendered": str(row.get("size", ""))}


def normalize(cid, row, owner, origin):
    ts = valid_timestamp(row.get("ts"))
    parent = row.get("thread_ts")
    if parent:
        valid_timestamp(parent)
    author = row.get("user") or row.get("bot_id") or SYSTEM_USER
    if not isinstance(author, str) or (author != SYSTEM_USER and not SOURCE_ID.fullmatch(author)):
        raise ValueError("invalid source identity")
    return {
        "channel_id": cid, "ts": ts, "thread_ts": parent if parent != ts else None,
        "is_thread_reply": bool(parent and parent != ts),
        "user_id": author, "text": row.get("text") or "",
        "reactions": reactions(row.get("reactions")),
        "files": [file_reference(item) for item in row.get("files", [])],
        "permalink": origin + "/archives/" + cid + "/p" + ts.replace(".", ""),
        "slack_raw": row,
    }


def profile(row):
    details = row.get("profile") or {}
    return {"id": row["id"], "name": row.get("name") or row["id"],
            "real_name": row.get("real_name") or details.get("real_name") or "",
            "display_name": details.get("display_name") or "",
            "email": details.get("email") or "", "profile": details,
            "deleted": bool(row.get("deleted")), "is_bot": bool(row.get("is_bot")),
            "kind": user_kind(row["id"], is_bot=row.get("is_bot")),
            "team_id": row.get("team_id"), "slack_raw": row}


def unavailable_profile(uid, *, kind=None, name=None, raw=None):
    kind = kind or user_kind(uid)
    return {"id": uid, "name": name or uid, "real_name": name or uid,
            "display_name": name or uid, "email": "", "profile": {},
            "deleted": True, "is_bot": kind != "human", "kind": kind,
            "profile_unavailable": True, "slack_raw": raw or {}}
