"""Reconcile source keys against destination posts and check conversation access."""

from __future__ import annotations
import hashlib
from urllib.parse import quote
from .migration_common import require, MigrationError
from .import_bundle import source_key


def destination_team(client, name):
    try:
        return client.request("GET", "/teams/name/" + quote(name, safe=""))
    except MigrationError as error:
        if error.details.get("status") == 404:
            return None
        raise


def _direct_candidates(client, archive, users):
    owner = users[archive.owner]
    if not owner["id"]:
        return []
    result = client.request("GET", "/users/" + owner["id"] + "/channels")
    return [row for row in result if row["type"] in ("D", "G")]


def _find_group(client, identities, candidates):
    matches = []
    for row in candidates:
        if row["type"] != "G":
            continue
        members = {member["user_id"] for member in client.members(row["id"])}
        if members == identities:
            matches.append(row)
    require(len(matches) <= 1, "ambiguous_direct_destination")
    return matches[0] if matches else None


def _find_direct(client, plan, users, candidates):
    identities = {users[uid]["id"] for uid in plan["members"]}
    if None in identities:
        return None
    if plan["type"] != "D":
        return _find_group(client, identities, candidates)
    names = list(identities)
    if len(names) == 1:
        names *= 2
    name = "__".join(sorted(names))
    return next((row for row in candidates if row["name"] == name), None)


def _channel_named(plan, regular, team, name):
    if not team:
        return None
    matches = [c for c in regular if c["team_id"] == team["id"] and c["name"] == name]
    require(len(matches) <= 1, "ambiguous_destination_channel")
    return matches[0] if matches else None


def _scoped_channel(plan, regular, team):
    plan["name"] = (
        "slack-" + plan["workspace_id"].lower() + "-" + plan["source_id"].lower()
    )[:64]
    target = _channel_named(plan, regular, team, plan["name"])
    require(
        not target or plan["purpose"] in target.get("purpose", ""),
        "unbound_destination_channel",
    )
    return target


def _find_channel(plan, regular, team):
    target = _channel_named(plan, regular, team, plan["name"])
    if not target or plan["purpose"] in target.get("purpose", ""):
        return target
    legacy = "Historical Slack conversation " + plan["source_id"]
    if legacy in target.get("purpose", ""):
        plan["needs_workspace_proof"] = True
        return target
    return _scoped_channel(plan, regular, team)


def verify_channel_workspaces(client, archive, users, plans, team, posts):
    proven = {
        (
            post.get("props", {}).get("chatapp_slack_import", {}).get("channel_id"),
            post["channel_id"],
        )
        for post in posts.values()
    }
    changed = False
    regular = None
    for plan in plans.values():
        if not plan.pop("needs_workspace_proof", False):
            continue
        if (plan["source_id"], plan.get("target_id")) in proven:
            continue
        if regular is None:
            regular = client.channels()
        plan.pop("target_id", None)
        plan["legacy_namespace_fallback"] = True
        target = _scoped_channel(plan, regular, team)
        _bind_target(client, plan, target, users)
        changed = True
    return changed


def _bind_target(client, plan, target, users):
    if not target:
        return
    require(
        target["type"] == plan["type"],
        "destination_channel_privacy_mismatch",
        channel_id=plan["source_id"],
    )
    plan["target_id"] = target["id"]
    if plan["type"] != "P":
        return
    allowed = {users[uid]["id"] for uid in plan["members"] if users[uid]["id"]}
    existing = {member["user_id"] for member in client.members(target["id"])}
    require(
        existing <= allowed,
        "private_channel_membership_conflict",
        channel_id=plan["source_id"],
        extra_count=len(existing - allowed),
    )


def bind_channels(client, archive, users, plans, team):
    regular = client.channels() if team else []
    direct = _direct_candidates(client, archive, users)
    for plan in plans.values():
        target = (
            _find_direct(client, plan, users, direct)
            if plan["kind"] == "direct"
            else _find_channel(plan, regular, team)
        )
        _bind_target(client, plan, target, users)
    return plans


def scan_posts(client, workspace, plans, progress=None):
    result = {}
    targets = {p["target_id"] for p in plans.values() if p.get("target_id")}
    for index, cid in enumerate(sorted(targets)):
        if progress:
            progress(
                {
                    "stage": "reconcile",
                    "message": "Checking existing Mattermost history",
                    "completed": index,
                    "total": len(targets),
                    "status": "running",
                }
            )
        for post in client.posts(cid):
            source = post.get("props", {}).get("chatapp_slack_import", {})
            if source.get("workspace_id") != workspace:
                continue
            key = (
                workspace,
                source.get("channel_id"),
                source.get("ts") or source.get("source_ts"),
            )
            require(
                key not in result,
                "duplicate_destination_source_key",
                source_channel=key[1],
                source_ts=key[2],
            )
            result[key] = post
    return result


def changed_messages(archive, existing):
    changed = []
    for row in archive.messages.values():
        post = existing.get(source_key(archive.workspace, row))
        if not post:
            continue
        original = (
            post.get("props", {})
            .get("chatapp_slack_import", {})
            .get("original_text_sha256")
        )
        if original != hashlib.sha256(row["text"].encode()).hexdigest():
            changed.append(
                {
                    "channel_id": row["channel_id"],
                    "ts": row["ts"],
                    "reason": "source_message_changed",
                }
            )
    return changed


def _new_files(archive, row, metadata):
    current = {item["id"]: item for item in metadata.get("files", [])}
    for reference in row.get("files", []):
        expected = archive.files.get(reference["id"], {})
        known = current.get(reference["id"], {})
        if expected.get("available") and (
            not known.get("available") or expected.get("sha256") != known.get("sha256")
        ):
            return True
    return False


def _needs_post_update(archive, row, post):
    if not post:
        return True
    metadata = post.get("props", {}).get("chatapp_slack_import", {})
    if metadata.get("pending_native_update"):
        return True
    if (
        metadata.get("original_text_sha256")
        != hashlib.sha256(row["text"].encode()).hexdigest()
    ):
        return True
    if row.get("reactions", []) != metadata.get("reaction_observations", []):
        return True
    return _new_files(archive, row, metadata)


def selected_messages(archive, existing):
    return {
        key
        for key, row in archive.messages.items()
        if _needs_post_update(
            archive, row, existing.get(source_key(archive.workspace, row))
        )
    }


def reconcile_users(client, users):
    targets = {row["username"]: row for row in client.users()}
    for user in users.values():
        target = targets.get(user["username"])
        require(target is not None, "destination_identity_missing")
        if user["id"]:
            require(target["id"] == user["id"], "destination_identity_changed")
        user["id"] = target["id"]
        if user["new"]:
            require(target.get("delete_at", 0) > 0, "historical_account_is_active")
    return users


def _ensure_team_member(client, team, user):
    try:
        client.request("GET", "/teams/" + team["id"] + "/members/" + user["id"])
    except MigrationError as error:
        if error.details.get("status") != 404:
            raise
        client.request(
            "POST",
            "/teams/" + team["id"] + "/members",
            {"team_id": team["id"], "user_id": user["id"]},
        )


def _apply_channel_members(client, plan, users, team):
    cid = plan["target_id"]
    current = {item["user_id"] for item in client.members(cid)}
    for uid in plan["members"]:
        user = users[uid]
        if user["id"] in current or user["disabled"]:
            continue
        _ensure_team_member(client, team, user)
        client.request(
            "POST",
            "/channels/" + cid + "/members",
            {"user_id": user["id"], "post_root_id": ""},
        )


def apply_memberships(client, plans, users, team):
    changes = membership_changes(client, plans, users)
    if not changes:
        return
    preflight_memberships(client, plans, users)
    for plan, uid in changes:
        user = users[uid]
        _ensure_team_member(client, team, user)
        client.request(
            "POST",
            "/channels/" + plan["target_id"] + "/members",
            {"user_id": user["id"]},
        )


def verify_posts(archive, users, plans, existing):
    missing, verified = [], 0
    for row in archive.messages.values():
        key = source_key(archive.workspace, row)
        post = existing.get(key)
        if not post:
            missing.append({"channel_id": row["channel_id"], "ts": row["ts"]})
            continue
        require(
            post["channel_id"] == plans[row["channel_id"]]["target_id"],
            "post_channel_mismatch",
        )
        require(
            post["user_id"] == users[row["user_id"]]["id"],
            "post_author_mismatch",
            channel_id=row["channel_id"],
            ts=row["ts"],
        )
        if row.get("is_thread_reply"):
            parent = existing.get(
                (archive.workspace, row["channel_id"], row["thread_ts"])
            )
            require(
                parent and post.get("root_id") == parent["id"], "thread_root_mismatch"
            )
        verified += 1
    require(not missing, "native_import_incomplete", missing_count=len(missing))
    return verified


def verify_source_bindings(archive, users, plans, existing):
    """Existing stable keys must keep their original actor and conversation."""
    for row in archive.messages.values():
        post = existing.get(source_key(archive.workspace, row))
        if post is None:
            continue
        require(
            post["channel_id"] == plans[row["channel_id"]].get("target_id"),
            "post_channel_mismatch",
            channel_id=row["channel_id"],
            ts=row["ts"],
        )
        require(
            post["user_id"] == users[row["user_id"]]["id"],
            "source_identity_requires_mapping",
            slack_id=row["user_id"],
            target_user_id=post["user_id"],
        )


def membership_changes(client, plans, users):
    result = []
    for plan in plans.values():
        if plan["kind"] != "channel":
            continue
        current = (
            {item["user_id"] for item in client.members(plan["target_id"])}
            if plan.get("target_id")
            else set()
        )
        for uid in plan["members"]:
            user = users[uid]
            if user["id"] and not user["disabled"] and user["id"] not in current:
                result.append((plan, uid))
    return result


def preflight_memberships(client, plans, users):
    changes = membership_changes(client, plans, users)
    if changes:
        settings = client.request("GET", "/config")
        require(
            settings.get("TeamSettings", {}).get("EnableJoinLeaveMessageByDefault")
            is False,
            "silent_membership_requires_server_import",
        )
    return len(changes)
