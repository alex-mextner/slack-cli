"""Reconcile source keys against destination posts and check conversation access."""

from __future__ import annotations
import hashlib
import re
from urllib.parse import quote
from .migration_common import require, timestamp, MigrationError
from .import_bundle import source_key
from .import_channels import conversation_purpose
from .slack_identity import is_bot_id, user_kind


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


def _marks(channel, marker):
    """Whether the channel's purpose carries the import marker as a whole token.

    A person may add a note after the marker, but "... conversation C1" must not claim a
    channel marked "... conversation C10".
    """
    pattern = r"(?<![A-Za-z0-9])" + re.escape(marker) + r"(?![A-Za-z0-9])"
    return re.search(pattern, channel.get("purpose") or "") is not None


def _creator_vouches(creator, operator_id, receives_posts):
    """Whether who made a channel shows that no member did.

    The importing administrator made it, or nobody is recorded: the bulk importer records no
    creator, a channel made through the API always does. The second is also the creator of every
    channel of every earlier import of anybody's history, so for a conversation the archive would
    put messages in it is no evidence; only a post of this archive says those messages belong there.
    """
    return creator == operator_id if creator else not receives_posts


# How many channels of the import's own names a conversation may have: one, and those a person declined.
SCOPED_NAMES = 20


def _scoped_names(plan):
    base = ("slack-" + plan["workspace_id"].lower() + "-" + plan["source_id"].lower())[:64]
    return [base, *(base[:61] + "-" + str(number) for number in range(2, SCOPED_NAMES + 1))]


def _scoped_channel(plan, regular, team):
    plan["name"] = _scoped_names(plan)[0]
    target = _channel_named(plan, regular, team, plan["name"])
    require(
        not target or _marks(target, plan["purpose"]),
        "unbound_destination_channel",
    )
    return target


def _legacy_channel_by_source(plan, regular, team):
    if not team:
        return None
    purpose = conversation_purpose(plan["source_id"])
    matches = [row for row in regular
               if row["team_id"] == team["id"] and row.get("purpose") == purpose]
    require(len(matches) <= 1, "ambiguous_legacy_destination_channel",
            channel_id=plan["source_id"])
    if not matches:
        return None
    plan["needs_workspace_proof"] = plan["legacy_marker"] = True
    plan["legacy_name_candidate"] = matches[0]["name"]
    return matches[0]


def _find_channel(plan, regular, team):
    target = _channel_named(plan, regular, team, plan["name"])
    if not target:
        return _legacy_channel_by_source(plan, regular, team)
    # A purpose is written by whoever created the channel, so a marker names a channel and
    # proves nothing: every adoption waits for verify_channel_workspaces to vouch for it.
    legacy = conversation_purpose(plan["source_id"])
    if _marks(target, legacy) and not _marks(target, plan["purpose"]):
        plan["legacy_marker"] = True
    if plan.get("legacy_marker") or _marks(target, plan["purpose"]):
        plan["needs_workspace_proof"] = True
        return target
    target = _scoped_channel(plan, regular, team)
    if target:
        plan["needs_workspace_proof"] = True
    return target


def _workspace_channel_proofs(archive, posts):
    """Which destination channels hold history of this workspace's Slack channels.

    Only a post that carries the key of a message this archive itself describes can vouch:
    the time of such a post is a past time only an administrator can set, so no member can
    make a channel of their own look like the import's.
    """
    proven = set()
    for (workspace, channel, ts), post in posts.items():
        if workspace == archive.workspace and (channel, ts) in archive.messages:
            proven.add((channel, post["channel_id"]))
    return proven


def _proved_by_posts(plan, proven):
    return (plan["source_id"], plan.get("target_id")) in proven


def _vouched(plan, proven, operator_id, receiving):
    """What a purpose marker needs besides itself before its channel may be adopted.

    Either a post of this archive in that channel (a past time that only an administrator
    can give a post), or a channel no member made, see _creator_vouches. The legacy marker does
    not name the workspace, so only the posts can say which workspace it was.
    """
    if _proved_by_posts(plan, proven):
        return True
    creator = plan.get("destination_creator", "")
    return not plan.get("legacy_marker") and _creator_vouches(creator, operator_id, plan["source_id"] in receiving)


def _holds_archive_post(client, archive, source_id, channel):
    """Whether a channel holds a post of this archive's messages of one conversation.

    For a channel that was found after the posts had been scanned, so they are read here.
    """
    for post in client.posts(channel["id"]):
        key = imported_key(post, archive.workspace)
        if key is not None and key[0] == source_id and key in archive.messages:
            return True
    return False


def _scoped_history(client, archive, plan, regular, team):
    """The scoped channel, when it carries this archive's marker and holds a post of this archive: the history is there.

    A plain channel that only its creator vouches for may be an ordinary one the importing administrator made, to which
    a member copied the marker after the history had gone to the scoped one. The history decides, not that channel.
    """
    for name in _scoped_names(plan):
        channel = _channel_named(plan, regular, team, name)
        if channel is None or channel["id"] == plan["target_id"] or not _marks(channel, plan["purpose"]):
            continue
        if _holds_archive_post(client, archive, plan["source_id"], channel):
            return channel
    return None


def _leftover(plan, channel):
    """What a person needs to decide about a channel nothing vouches for: which it is and why it is asked about.

    An archived channel keeps its name, so it is matched like any other; the person must know.
    """
    creator = channel.get("creator_id", "")
    archived = bool(channel.get("delete_at"))
    who = "created by account " + creator if creator else "no recorded creator"
    return {"channel_id": channel["id"], "name": channel["name"], "source_id": plan["source_id"],
            "team": plan.get("team", ""), "private": channel["type"] == "P", "creator": creator, "archived": archived,
            "reason": ("archived, " if archived else "") + who + ", holds no post of this archive"}


def _adopt(client, plan, users):
    plan.pop("needs_workspace_proof", None)
    if "legacy_name_candidate" in plan:
        plan["name"] = plan.pop("legacy_name_candidate")
    _require_fitting(client, plan, users)


def _propose(client, plan, channel, users):
    """Point a plan at a channel only a person can vouch for, and record what they are asked."""
    row = _leftover(plan, channel)
    plan["name"] = channel["name"]
    _bind_target(client, plan, channel, users, vouched=False)
    try:
        _require_fitting(client, plan, users)
    except MigrationError as misfit:
        # Not an error yet: the person can decline this channel, and then it does not matter.
        row["problem"] = misfit.code
    plan["adoption"] = row


def _own_channel(client, plan, regular, team, operator_id, receiving, declined, users):
    """Settle a plan on the import's own channel names: a vouched or proposed channel, or a new one."""
    for number, name in enumerate(_scoped_names(plan)):
        channel = _scoped_channel(plan, regular, team) if number == 0 else _channel_named(plan, regular, team, name)
        plan["name"] = name
        if channel is None:
            return
        if channel["id"] in declined or not _marks(channel, plan["purpose"]):
            continue
        if _creator_vouches(channel.get("creator_id", ""), operator_id, receiving):
            _bind_target(client, plan, channel, users)
        else:
            _propose(client, plan, channel, users)
        return
    raise MigrationError("channel_names_exhausted", channel_id=plan["source_id"])


def verify_channel_workspaces(client, archive, users, plans, team, posts, operator_id=None, declined=()):
    """Vouch for every channel found by its marker, or propose it to the person (plan["adoption"]).

    An import that stopped part way leaves channels with the marker and no posts, and any member can write the
    same purpose on a channel of their own. Such a channel is used only after require_confirmed_adoption;
    a declined one is passed over, and the conversation gets a channel of its own.
    """
    proven = _workspace_channel_proofs(archive, posts)
    receiving = {channel for channel, _ in archive.messages}
    changed = False
    regular = None
    for plan in plans.values():
        if not plan.get("needs_workspace_proof"):
            continue
        if _proved_by_posts(plan, proven):
            _adopt(client, plan, users)
            continue
        if regular is None:
            regular = client.channels()
        # The scoped channel comes first, and its posts were not scanned: they say where the history is.
        history = _scoped_history(client, archive, plan, regular, team)
        if history is None and _vouched(plan, proven, operator_id, receiving) and plan["target_id"] not in declined:
            _adopt(client, plan, users)
            continue
        require(not plan.get("legacy_name_candidate"),
                "legacy_channel_workspace_unverified", channel_id=plan["source_id"])
        plan.pop("needs_workspace_proof", None)
        found_id = plan.pop("target_id")
        found = next((row for row in regular if row["id"] == found_id), None)
        plan["legacy_namespace_fallback"] = True
        if history is not None:
            plan["name"] = history["name"]
            _bind_target(client, plan, history, users)
        # The older marker names no workspace, so the channel it found is never proposed.
        elif found and not plan.get("legacy_marker") and found["id"] not in declined:
            _propose(client, plan, found, users)
        else:
            _own_channel(client, plan, regular, team, operator_id, plan["source_id"] in receiving, declined, users)
        changed = True
    return changed


def adoption_candidates(plans):
    return sorted((plan["adoption"] for plan in plans.values() if "adoption" in plan), key=lambda row: row["channel_id"])


def channel_activity(client, candidates):
    """Shown beside the candidates, outside the reviewed plan: a member's post must not change what was approved."""
    if not candidates:
        return {}
    known = {row["id"]: row for row in client.channels()}
    return {row["channel_id"]: {"posts": known.get(row["channel_id"], {}).get("total_msg_count"),
                                "created_at": known.get(row["channel_id"], {}).get("create_at")} for row in candidates}


def require_confirmed_adoption(candidates, confirmed):
    """Exactly the listed channels must be confirmed: a missing or an extra ID means another list was reviewed."""
    listed = {row["channel_id"] for row in candidates}
    chosen = listed if confirmed == "all" else set(confirmed or ())
    waiting = [row for row in candidates if row["channel_id"] not in chosen]
    require(not waiting, "channel_adoption_unconfirmed", channel_ids=[row["channel_id"] for row in waiting],
            count=len(waiting), unvouched_channels=waiting)
    require(chosen <= listed, "channel_adoption_mismatch", channel_ids=sorted(chosen - listed))
    unfit = [row for row in candidates if row.get("problem")]
    require(not unfit, "channel_adoption_unfit", channel_ids=[row["channel_id"] for row in unfit],
            count=len(unfit), unvouched_channels=unfit)


def channel_ids(values):
    """Channel IDs a person typed or a window sent, or "all"."""
    if values in (None, "all"):
        return values
    values = [values] if isinstance(values, str) else values
    require(isinstance(values, (list, tuple, set)) and all(
        isinstance(value, str) and (value == "all" or re.fullmatch(r"[a-z0-9]{26}", value)) for value in values),
        "invalid_channel_id")
    return "all" if "all" in values else sorted(set(values))


def _bind_target(client, plan, target, users, *, vouched=True):
    """Point a plan at a destination channel, and refuse one that does not fit the conversation.

    A channel found only by its marker is not checked before something vouches for it: any
    member can write that marker on a channel of their own, and a refusal there would let
    them block the import of a known conversation.
    """
    if not target:
        return
    plan["target_id"] = target["id"]
    plan["destination_type"] = target["type"]
    plan["destination_creator"] = target.get("creator_id", "")
    plan["destination_archived"] = bool(target.get("delete_at"))
    if vouched:
        _require_fitting(client, plan, users)


def _require_fitting(client, plan, users):
    require(
        plan["destination_type"] == plan["type"],
        "destination_channel_privacy_mismatch",
        channel_id=plan["source_id"],
    )
    if plan["type"] != "P":
        return
    allowed = {users[uid]["id"] for uid in plan["members"] if users[uid]["id"]}
    existing = {member["user_id"] for member in client.members(plan["target_id"])}
    require(
        existing <= allowed,
        "private_channel_membership_conflict",
        channel_id=plan["source_id"],
        extra_count=len(existing - allowed),
    )


def bind_channels(client, archive, users, plans, team, *, settled=False):
    """Find the destination of every plan. `settled` is for after the import, when the channels
    were vouched for already and are checked at once instead of by verify_channel_workspaces."""
    regular = client.channels() if team else []
    direct = _direct_candidates(client, archive, users)
    for plan in plans.values():
        target = (
            _find_direct(client, plan, users, direct)
            if plan["kind"] == "direct"
            else _find_channel(plan, regular, team)
        )
        _bind_target(client, plan, target, users, vouched=settled or not plan.get("needs_workspace_proof"))
    return plans


def _scan_progress(progress, completed, total, posts):
    if progress:
        message = "Checking existing Mattermost history"
        if posts:
            message += f" ({posts:,} posts read in the current conversation)"
        progress({"stage": "reconcile", "message": message, "completed": completed,
                  "total": total, "posts_checked": posts, "status": "running"})


def imported_key(post, workspace):
    """The (Slack channel, ts) a destination post was imported under, or None.

    A post's props are chosen by whoever posts it, so any member can put an import marker
    on an ordinary post. An importer writes the Slack time as the post time, and Mattermost
    lets only system administrators choose a post time, so a marker whose time disagrees
    with its own timestamp is not an import and must not reconcile, re-attribute or prove.
    """
    props = post.get("props")
    marker = props.get("chatapp_slack_import") if isinstance(props, dict) else None
    if not isinstance(marker, dict) or marker.get("workspace_id") != workspace:
        return None
    channel, ts = marker.get("channel_id"), marker.get("ts") or marker.get("source_ts")
    if not isinstance(channel, str) or not isinstance(ts, str):
        return None
    try:
        created = timestamp(ts)[1]
    except MigrationError:
        return None
    return (channel, ts) if post.get("create_at") == created else None


def scan_posts(client, workspace, plans, progress=None):
    result = {}
    targets = {p["target_id"] for p in plans.values() if p.get("target_id")}
    for index, cid in enumerate(sorted(targets)):
        _scan_progress(progress, index, len(targets), 0)
        for count, post in enumerate(client.posts(cid), 1):
            if count % 1000 == 0:
                _scan_progress(progress, index, len(targets), count)
            imported = imported_key(post, workspace)
            if imported is None:
                continue
            key = (workspace, *imported)
            require(
                key not in result,
                "duplicate_destination_source_key",
                source_channel=key[1],
                source_ts=key[2],
            )
            result[key] = post
    return result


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


def _recorded_actor(post):
    actor = post.get("props", {}).get("chatapp_slack_import", {}).get("user_id")
    return actor if isinstance(actor, str) else None


def _recorded_identity(uid, post, accounts):
    account = accounts.get(post["user_id"])
    require(account, "destination_identity_missing", slack_id=uid)
    return {
        "slack_id": uid,
        "username": account["username"],
        "id": account["id"],
        "email": account.get("email", ""),
        "new": False,
        "disabled": bool(account.get("delete_at")),
        "kind": user_kind(uid, is_bot=is_bot_id(uid)),
    }


def keep_recorded_authors(archive, users, targets, existing):
    """Keep each existing post with the actor it was imported with.

    Slack can re-attribute an old message between two exports, for example system
    notices that moved from a bot to the "Slack" user. Native import matches an
    existing post by time, text and author, so writing it under the new actor would
    duplicate it. Bind such a row, in place, to the recorded actor, resolving an actor
    that this archive no longer names to the destination account that authored the
    post, and return the changes for the operator to review.
    """
    accounts = {account["id"]: account for account in targets}
    changes = []
    for row in archive.messages.values():
        post = existing.get(source_key(archive.workspace, row))
        recorded = _recorded_actor(post) if post else None
        if recorded is None or recorded == row["user_id"]:
            continue
        if recorded not in users:
            users[recorded] = _recorded_identity(recorded, post, accounts)
        changes.append(
            {
                "channel_id": row["channel_id"],
                "ts": row["ts"],
                "source_actor": row["user_id"],
                "recorded_actor": recorded,
            }
        )
        row["user_id"] = recorded
    return changes
