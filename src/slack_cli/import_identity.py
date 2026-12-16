"""Bind Slack authors to exact existing users or disabled historical accounts."""

from __future__ import annotations
import json
from pathlib import Path
import re
from .migration_common import MigrationError, require
from .slack_identity import SYSTEM_USER_IDS

USERNAME = re.compile(r"[a-z][a-z0-9._-]{2,63}\Z")


def _identity_row(row):
    """One mapping row: a username, or an object whose username and target ID are text."""
    if isinstance(row, str):
        row = {"username": row}
    require(isinstance(row, dict), "invalid_identity_map")
    for key in ("username", "target_existing_user_id"):
        require(row.get(key) is None or isinstance(row[key], str), "invalid_identity_map")
    for key in ("new", "disable_new_account"):
        require(type(row.get(key, False)) is bool, "invalid_identity_map")
    return row


def _listed_rows(rows):
    """The earlier list form: one object per Slack user.

    It names the user as slack_id (or slack_user_id) and the Mattermost account as
    username (or target_username).
    """
    result = {}
    for row in rows:
        require(isinstance(row, dict), "invalid_identity_map")
        uid = row.get("slack_id", row.get("slack_user_id"))
        require(isinstance(uid, str) and bool(uid) and uid not in result, "invalid_identity_map")
        username = row.get("username", row.get("target_username"))
        result[uid] = _identity_row({**row, **({} if username is None else {"username": username})})
    return result


def load_mapping(value, archive):
    if value is None:
        return {}
    if isinstance(value, (str, Path)):
        try:
            value = json.loads(Path(value).read_text(encoding="utf-8"))
        except ValueError:
            raise MigrationError("invalid_identity_map") from None
    if isinstance(value, list):
        return _listed_rows(value)
    require(isinstance(value, dict), "invalid_identity_map")
    require(
        value.get("workspace_id", archive.workspace) == archive.workspace,
        "identity_workspace_mismatch",
    )
    require(
        value.get("owner_slack_id", archive.owner) == archive.owner,
        "identity_owner_mismatch",
    )
    rows = value.get("users")
    if rows is None:
        rows = {k: v for k, v in value.items() if k not in ("workspace_id", "owner_slack_id")}
    if isinstance(rows, list):
        return _listed_rows(rows)
    require(isinstance(rows, dict), "invalid_identity_map")
    return {uid: _identity_row(row) for uid, row in rows.items()}


def source_users(archive):
    users = {}
    referenced = {archive.owner}
    for channel in archive.conversations.values():
        referenced.update(channel.get("members", []))
        if channel.get("user_id"):
            referenced.add(channel["user_id"])
    for row in archive.messages.values():
        referenced.add(row["user_id"])
        referenced.update(re.findall(r"<@([A-Z][A-Z0-9]+)(?:\|[^>]+)?>", row["text"]))
        for reaction in row.get("reactions", []):
            referenced.update(reaction.get("users", []))
    for uid in referenced:
        row = archive.users.get(uid, {"id": uid, "kind": "human"})
        # Exports written before Slack's own users were classified store them as people.
        users[uid] = {**row, "kind": "system"} if uid in SYSTEM_USER_IDS else row
    return users


def _candidates(username, email, targets):
    if username:
        require(USERNAME.fullmatch(username), "invalid_identity_username")
        return [u for u in targets if u["username"] == username]
    if email:
        return [u for u in targets if u.get("email", "").casefold() == email.casefold()]
    return []


def _historical_candidate(source, targets, workspace):
    uid = source["id"].lower().replace("_", "-")
    names = {("slack-" + uid)[:64], ("slack-" + workspace.lower() + "-" + uid)[:64]}
    scoped_email = (
        source["id"].lower() + "." + workspace.lower() + "@slack-import.invalid"
    )
    legacy_email = source["id"].lower() + "@slack-import.invalid"
    candidates = []
    for target in targets:
        if target["username"] not in names or target.get("delete_at", 0) <= 0:
            continue
        email = target.get("email", "").casefold()
        if email == scoped_email:
            candidates.append(target)
        elif email == legacy_email:
            candidates.append({**target, "needs_workspace_proof": True})
    return candidates


def _may_create(explicit):
    """A mapped username that does not exist yet is created only when the row says so.

    The earlier reconciled plan expresses the same permission as disable_new_account.
    """
    return explicit.get("new") is True or explicit.get("disable_new_account") is True


def _match(source, targets, explicit, workspace):
    """The existing account for a Slack user and what the match rests on.

    The basis is identity_map (the operator named the account), archive_email (only the
    email the archive claims for the user), historical_account (a disabled account of an
    earlier import) or new.
    """
    username = explicit.get("username")
    source_email = source.get("email") or source.get("profile", {}).get("email")
    candidates = _candidates(username, source_email, targets)
    basis = "identity_map" if username else "archive_email"
    if not candidates and not username:
        candidates = _historical_candidate(source, targets, workspace)
        basis = "historical_account"
    require(len(candidates) <= 1, "ambiguous_identity", slack_id=source["id"])
    existing_id = explicit.get("target_existing_user_id")
    if existing_id:
        require(
            candidates and candidates[0]["id"] == existing_id, "identity_target_changed"
        )
        basis = "identity_map"
    if username and not candidates:
        # A misspelt username must not quietly become a new account that then
        # receives the person's whole history.
        require(
            _may_create(explicit),
            "identity_username_not_found",
            slack_id=source["id"],
            username=username,
        )
    return (candidates[0], basis) if candidates else (None, "new")


def _new_identity(source, explicit, targets, workspace):
    username = (
        explicit.get("username")
        or ("slack-" + source["id"].lower().replace("_", "-"))[:64]
    )
    if not explicit.get("username") and any(u["username"] == username for u in targets):
        username = (
            "slack-" + workspace.lower() + "-" + source["id"].lower().replace("_", "-")
        )[:64]
    require(USERNAME.fullmatch(username), "invalid_identity_username")
    require(
        not any(u["username"].casefold() == username.casefold() for u in targets),
        "identity_username_collision",
    )
    kind = source.get("kind", "bot" if source.get("is_bot") else "human")
    # The address the archive gives is a claim about a person who may have no account here yet.
    # An account that held it would block their own sign-up ("email already exists"), so the
    # account the import creates always carries a placeholder and the real address is kept only
    # as provenance, in the preview.
    source_email = source.get("email") or source.get("profile", {}).get("email") or ""
    email = source["id"].lower() + "." + workspace.lower() + "@slack-import.invalid"
    require(
        not any(u.get("email", "").casefold() == email.casefold() for u in targets),
        "identity_email_collision",
    )
    display = (
        source.get("real_name")
        or source.get("display_name")
        or source.get("name")
        or source["id"]
    )
    return {
        "slack_id": source["id"],
        "username": username,
        "id": None,
        "email": email,
        "display_name": display[:64],
        "new": True,
        "disabled": True,
        "kind": kind,
        "source_email": source_email if kind == "human" else "",
    }


def resolve_identities(archive, targets, identity_map=None):
    explicit = load_mapping(identity_map, archive)
    users, used = {}, set()
    for uid, source in sorted(source_users(archive).items()):
        target, basis = _match(source, targets, explicit.get(uid, {}), archive.workspace)
        if target:
            result = {
                "slack_id": uid,
                "username": target["username"],
                "id": target["id"],
                "email": target.get("email", ""),
                "new": False,
                "disabled": bool(target.get("delete_at")),
                "kind": source.get("kind", "human"),
                "needs_workspace_proof": target.get("needs_workspace_proof", False),
                "basis": basis,
            }
        else:
            result = {
                **_new_identity(source, explicit.get(uid, {}), targets, archive.workspace),
                "basis": basis,
            }
        require(result["username"] not in used, "noninjective_identity_map")
        used.add(result["username"])
        users[uid] = result
    return users


def unconfirmed_matches(users):
    """Authors bound to an existing account only by the email the archive claims.

    The archive is unauthenticated input: whoever hands it over can write any email into
    it, so such a match must be confirmed by a person before any history is attributed.
    A deactivated account is no exception: it still carries a real person's name, and the
    history appears under it as soon as it is reactivated.
    """
    return [
        {"slack_id": uid, "username": user["username"], "email": user["email"],
         **({"deactivated": True} if user["disabled"] else {})}
        for uid, user in sorted(users.items())
        if user.get("basis") == "archive_email"
    ]


def verify_historical_workspaces(users, posts):
    proven = {
        (
            post.get("props", {}).get("chatapp_slack_import", {}).get("user_id"),
            post["user_id"],
        )
        for post in posts.values()
    }
    for uid, user in users.items():
        if user.get("needs_workspace_proof"):
            require(
                (uid, user["id"]) in proven,
                "historical_identity_requires_mapping",
                slack_id=uid,
            )
