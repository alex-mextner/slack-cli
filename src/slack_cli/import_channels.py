"""Translate conversation topology while preserving private member boundaries."""

from __future__ import annotations
import re
from .migration_common import require

DIRECT = ("Direct Message", "Group Direct Message")


def conversation_purpose(source_id):
    """The marker the first importer wrote; it names the conversation but not its workspace."""
    return "Historical Slack conversation " + source_id


def participants(channel, owner, users, allow_large=False):
    members = set(
        channel.get("members")
        or (
            [owner, channel.get("user_id")]
            if channel["type"] == "Direct Message"
            else []
        )
    )
    require(
        None not in members and owner in members,
        "source_membership_incomplete",
        channel_id=channel["id"],
    )
    require(members <= users.keys(), "unmapped_channel_member")
    if channel["type"] == "Direct Message":
        require(len(members) <= 2, "invalid_direct_members")
    else:
        require(
            len(members) >= 3 and (allow_large or len(members) <= 8),
            "unsupported_group_size",
            channel_id=channel["id"],
            members=len(members),
        )
    names = sorted(users[uid]["username"] for uid in members)
    return members, names if len(names) > 1 else names * 2


def channel_plans(archive, users, team, mapping=None):
    mapping = mapping or {}
    result, pairs, slugs = {}, set(), {}
    for cid, channel in sorted(archive.conversations.items()):
        _require_membership(channel)
        direct = _direct_plan(channel, archive.owner, users, team, pairs)
        if direct:
            _reserve_channel(slugs, direct)
            result[cid] = direct
            continue
        require(
            channel["type"] in ("Public Channel", "Private Channel"),
            "unsupported_conversation_type",
            channel_id=cid,
        )
        raw_name = (
            mapping.get(cid, {}).get("name") or channel.get("name") or cid.lower()
        )
        name = re.sub("[^a-z0-9_-]", "-", raw_name.lower()).strip("-_")[:64]
        if len(name) < 2:
            name = "slack-" + cid.lower()
        _reserve_name(slugs, name, cid)
        members = channel.get("members", [])
        require(
            bool(members) or channel["type"] == "Public Channel",
            "private_membership_incomplete",
            channel_id=cid,
        )
        require(set(members) <= users.keys(), "unmapped_channel_member")
        result[cid] = {
            "kind": "channel",
            "type": "O" if channel["type"] == "Public Channel" else "P",
            "team": team,
            "name": name,
            "display_name": (channel.get("name") or name)[:64],
            "members": members,
            "source_id": cid,
            "archived": bool(channel.get("is_archived")),
            "purpose": conversation_purpose(cid),
            "header": _plain(channel.get("topic"))[:1024],
        }
    for plan in result.values():
        plan["workspace_id"] = archive.workspace
        if plan["kind"] == "channel":
            plan["purpose"] = (
                "Historical Slack workspace "
                + archive.workspace
                + " conversation "
                + plan["source_id"]
            )
    return result


def _require_membership(channel):
    if channel["type"] in ("Private Channel", "Group Direct Message"):
        require(
            channel.get("membership_status") != "unavailable",
            "source_membership_unavailable",
            channel_id=channel["id"],
        )


def _reserve_name(slugs, name, cid):
    require(
        name not in slugs,
        "channel_name_collision",
        destination_name=name,
        channel_ids=sorted([slugs.get(name, cid), cid]),
    )
    slugs[name] = cid


def _reserve_channel(slugs, plan):
    if plan["kind"] == "channel":
        _reserve_name(slugs, plan["name"], plan["source_id"])


def _direct_plan(channel, owner, users, team, pairs):
    if channel["type"] not in DIRECT:
        return None
    if (
        channel["type"] == "Group Direct Message"
        and len(set(channel.get("members", []))) > 8
    ):
        return _large_group(channel, owner, users, team)
    members, names = participants(channel, owner, users)
    require(tuple(names) not in pairs, "duplicate_destination_direct_channel")
    pairs.add(tuple(names))
    return {
        "kind": "direct",
        "members": sorted(members),
        "names": names,
        "source_id": channel["id"],
        "type": "D" if channel["type"] == "Direct Message" else "G",
    }


def _large_group(channel, owner, users, team):
    members, _ = participants(channel, owner, users, allow_large=True)
    cid = channel["id"]
    return {
        "kind": "channel",
        "type": "P",
        "team": team,
        "name": "slack-group-" + cid.lower(),
        "display_name": (channel.get("name") or "Slack group " + cid)[:64],
        "members": sorted(members),
        "source_id": cid,
        "archived": bool(channel.get("is_archived")),
        "purpose": conversation_purpose(cid),
        "header": "Imported Slack group conversation",
        "fallback_from_group_dm": True,
    }


def _plain(value):
    if isinstance(value, dict):
        return str(value.get("value", ""))
    return str(value or "")


def channel_record(channel):
    if channel["kind"] == "direct":
        return {
            "type": "direct_channel",
            "direct_channel": {"members": channel["names"]},
        }
    fields = ("team", "name", "display_name", "type", "purpose", "header")
    native = {key: channel[key] for key in fields}
    if channel.get("archived"):
        native["deleted_at"] = 1
    return {"type": "channel", "channel": native}
