"""Preview native membership effects and preserve existing account settings."""
from __future__ import annotations

import copy
from .migration_common import MigrationError, require


# Only what the import could change by mistake: identity, authentication, roles and
# status. Notification preferences, timezone, custom status (props) and MFA enrollment
# change through ordinary use while a long import runs; comparing them would fail a
# finished import, and move the plan digest, for a change somebody else made.
ACCOUNT_FIELDS = (
    "id", "username", "email", "email_verified", "auth_service", "auth_data",
    "roles", "locale", "nickname", "first_name", "last_name", "position",
    "delete_at",
)


def protected_accounts(targets, users):
    wanted = {row["id"] for row in users.values() if row.get("id")}
    return {row["id"]: {key: copy.deepcopy(row.get(key)) for key in ACCOUNT_FIELDS}
            for row in targets if row["id"] in wanted}


def verify_accounts(client, before):
    current = {row["id"]: row for row in client.users()}
    for uid, original in before.items():
        observed = current.get(uid, {})
        changed = [key for key, value in original.items() if observed.get(key) != value]
        require(not changed, "existing_account_changed", user_id=uid, fields=changed)
    return len(before)


def archived_channels(plans):
    """The Slack conversations that are imported as archived channels.

    Mattermost does not add members to an archived channel, so none is added and the access
    to it is not verified: its history is imported and stays readable to administrators, and
    to whoever it is unarchived for. The preview lists these channels so nothing surprises.
    """
    return [{"channel_id": plan["source_id"], "channel_name": plan["name"], "members": len(plan["members"])}
            for plan in sorted(plans.values(), key=lambda row: row["source_id"])
            if plan["kind"] == "channel" and plan.get("archived")]


def membership_changes(client, plans, users):
    result = []
    for plan in sorted(plans.values(), key=lambda row: row["source_id"]):
        if plan["kind"] != "channel" or plan.get("archived"):
            continue
        current = ({item["user_id"] for item in client.members(plan["target_id"])}
                   if plan.get("target_id") else set())
        for uid in sorted(plan["members"]):
            user = users[uid]
            if user["id"] and not user["disabled"] and user["id"] not in current:
                result.append((plan, uid))
    return result


def private_additions(plans, memberships):
    """The people the import would add to private channels that already exist.

    A private channel's history is visible to whoever is a member, and who belongs is the
    archive's word, which anyone who handled the file could have edited. Adding someone to a
    channel the destination already has, whoever made it, hands them everything in it, so
    these additions wait for a person's explicit confirmation. A channel the import creates
    has no history yet and needs none.
    """
    by_source = {plan["source_id"]: plan for plan in plans.values()}
    channels = {}
    for row in memberships["memberships"]:
        plan = by_source[row["channel_id"]]
        if plan["type"] != "P" or not plan.get("target_id"):
            continue
        entry = channels.setdefault(row["channel_id"], {
            "channel_id": row["channel_id"], "channel_name": row["channel_name"],
            "target_channel_id": plan["target_id"], "usernames": []})
        entry["usernames"].append(row["username"])
    return [channels[key] for key in sorted(channels)]


def _team_member(client, team, user_id):
    if team is None:
        return False
    try:
        row = client.request("GET", "/teams/" + team["id"] + "/members/" + user_id)
        return row.get("delete_at", 0) == 0
    except MigrationError as error:
        if error.details.get("status") != 404:
            raise
        return False


def _channel_notice(user, account, operator):
    guest = "system_guest" in account.get("roles", "").split()
    if user["id"] == operator:
        return "system_guest_join_channel" if guest else "system_join_channel"
    return "system_add_guest_to_chan" if guest else "system_add_to_channel"


def _channel_change(plan, user, account, operator):
    return {"channel_id": plan["source_id"], "channel_name": plan["name"],
            "target_channel_id": plan.get("target_id"), "team_name": plan["team"],
            "user_id": user["id"], "username": user["username"], "actor_id": operator,
            "post_type": _channel_notice(user, account, operator)}


def _default_candidates(client, team, plans):
    if team is not None:
        return [row for row in client.channels() if row.get("team_id") == team["id"]]
    channels = [{"name": name, "type": "O"} for name in ("town-square", "off-topic")]
    channels.extend({"name": row["name"], "type": row["type"]}
                    for row in plans.values() if row["kind"] == "channel")
    return channels


def _default_channels(client, team, settings, plans):
    configured = settings.get("TeamSettings", {}).get("ExperimentalDefaultChannels")
    names = {"town-square", *(configured or ["off-topic"])}
    found = {}
    for row in _default_candidates(client, team, plans):
        if row["name"] not in names or row["type"] != "O" or row.get("delete_at"):
            continue
        found[row["name"]] = {"channel_name": row["name"], "target_channel_id": row.get("id")}
    return [found[name] for name in sorted(found)]


def _team_record(uid, changes, users, team, accounts, defaults):
    user = users[uid]
    guest = "system_guest" in accounts[user["id"]].get("roles", "").split()
    return {"user_id": user["id"], "username": user["username"],
            "team_id": team["id"] if team else None,
            "team_name": next(plan["team"] for plan, actor in changes if actor == uid),
            "default_channels": [] if guest else defaults}


def _team_notices(record):
    result = []
    for channel in record["default_channels"]:
        post_type = "system_join_team" if channel["channel_name"] == "town-square" else "system_join_channel"
        result.append({**channel, "user_id": record["user_id"], "username": record["username"],
                       "actor_id": record["user_id"], "team_name": record["team_name"],
                       "post_type": post_type})
    return result


def _team_changes(client, changes, users, team, accounts, plans):
    selected = sorted({uid for _, uid in changes})
    missing = [uid for uid in selected if not _team_member(client, team, users[uid]["id"])]
    if not missing:
        return [], []
    settings = client.request("GET", "/config")
    defaults = _default_channels(client, team, settings, plans)
    emit = settings.get("ServiceSettings", {}).get("ExperimentalEnableDefaultChannelLeaveJoinMessages", False)
    require(isinstance(emit, bool), "invalid_default_channel_notice_setting")
    teams = [_team_record(uid, changes, users, team, accounts, defaults) for uid in missing]
    notices = [notice for record in teams for notice in _team_notices(record)] if emit else []
    return teams, notices


def membership_plan(client, plans, users, team, targets):
    changes = membership_changes(client, plans, users)
    if not changes:
        return {"memberships": [], "team_memberships": [], "expected_notices": []}
    accounts = {row["id"]: row for row in targets}
    operator = client.me()["id"]
    memberships = [_channel_change(plan, users[uid], accounts[users[uid]["id"]], operator) for plan, uid in changes]
    teams, defaults = _team_changes(client, changes, users, team, accounts, plans)
    automatic = {(row["user_id"], channel["channel_name"]) for row in teams for channel in row["default_channels"]}
    notices = [row for row in memberships if (row["user_id"], row["channel_name"]) not in automatic]
    return {"memberships": memberships, "team_memberships": teams,
            "expected_notices": [*notices, *defaults]}


def apply_memberships(client, plans, users, team, approved):
    changes = membership_changes(client, plans, users)
    allowed = {(row["channel_id"], row["user_id"]): row for row in approved["memberships"]}
    require(all((plan["source_id"], users[uid]["id"]) in allowed for plan, uid in changes),
            "membership_plan_changed")
    allowed_teams = {row["user_id"] for row in approved["team_memberships"]}
    performed = []
    for plan, uid in changes:
        user_id = users[uid]["id"]
        if not _team_member(client, team, user_id):
            require(user_id in allowed_teams, "membership_plan_changed")
            client.request("POST", "/teams/" + team["id"] + "/members",
                           {"team_id": team["id"], "user_id": user_id})
        current = {row["user_id"] for row in client.members(plan["target_id"])}
        if user_id not in current:
            client.request("POST", "/channels/" + plan["target_id"] + "/members", {"user_id": user_id})
            performed.append({**allowed[(plan["source_id"], user_id)], "target_channel_id": plan["target_id"]})
    return performed
