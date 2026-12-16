"""Checkpointed conversation, thread, reaction, and identity collection."""
from __future__ import annotations

import json
import re

from .export_api import SlackAPIError, page_cursor
from .export_records import encode, normalize, profile, timestamp_key, unavailable_profile
from .export_thread_cache import reuse_complete_thread
from .slack_identity import is_bot_id

INACCESSIBLE = {"not_in_channel", "channel_not_found", "access_denied", "no_permission",
                "not_allowed", "restricted_action", "user_not_visible"}
UNKNOWN_PERSON = {"user_not_found", "user_not_visible", "team_not_found", "bot_not_found"}


def next_position(page, rows, method, position):
    cursor = page_cursor(page, method)
    result = {**position, "cursor": cursor, "done": False}
    if cursor:
        return result
    if not page.get("has_more"):
        return {**result, "done": True}
    if not rows or method not in {"conversations.history", "conversations.replies"}:
        raise RuntimeError(f"{method}: incomplete pagination")
    field = "latest" if method == "conversations.history" else "oldest"
    selector = min if field == "latest" else max
    boundary = selector((item["ts"] for item in rows), key=timestamp_key)
    previous = result.get(field)
    if previous and timestamp_key(previous) == timestamp_key(boundary):
        raise RuntimeError(f"{method}: timestamp pagination made no progress")
    result[field] = boundary
    result["inclusive"] = "false"
    return result


def page_parameters(params, position):
    result = dict(params)
    for key in ("cursor", "latest", "oldest", "inclusive"):
        if position.get(key):
            result[key] = position[key]
    return result


def fetch_pages(api, state, job, method, field, params, receive, progress, stage):
    position = state.job(job)
    reset = False
    while not position.get("done"):
        progress.check()
        request = page_parameters(params, position)
        try:
            page = api.call(method, **request)
        except SlackAPIError as error:
            if error.code != "invalid_cursor" or reset or not request.get("cursor"):
                raise
            state.reset_job(job)
            position, reset = {}, True
            continue
        rows = page.get(field)
        if not isinstance(rows, list):
            raise RuntimeError(f"{method}: missing response page data")
        next_page = next_position(page, rows, method, position)
        with state.transaction():
            receive(rows)
            if page.get("is_limited"):
                state.issue("history_limited_by_slack", job, channel_id=params.get("channel"))
            state.save_job(job, next_page)
        position = next_page
        progress.emit(stage, channel_id=params.get("channel"), messages=state.count("messages"),
                      page_items=len(rows), resumed=bool(request.get("cursor")))


def conversation_record(raw, scope):
    cid = raw.get("id", "")
    if not re.fullmatch(r"[CDG][A-Z0-9]+", cid):
        raise ValueError("invalid conversation identifier")
    if raw.get("is_im"):
        kind = "Direct Message"
    elif raw.get("is_mpim"):
        kind = "Group Direct Message"
    else:
        kind = "Private Channel" if raw.get("is_private") or raw.get("is_group") else "Public Channel"
    if scope == "dm" and kind not in {"Direct Message", "Group Direct Message"}:
        raise ValueError("Slack returned a non-DM in a personal export")
    return {"id": cid, "name": raw.get("name") or cid, "type": kind,
            "user_id": raw.get("user"), "members": [],
            "is_archived": bool(raw.get("is_archived")),
            "topic": raw.get("topic"), "purpose": raw.get("purpose"),
            "slack_raw": raw, "export_status": "pending"}


def inventory(api, state, scope, progress):
    types = "im,mpim" if scope == "dm" else "public_channel,private_channel,im,mpim"
    def receive(rows):
        for row in rows:
            state.conversation(conversation_record(row, scope))
    fetch_pages(api, state, "inventory", "conversations.list", "channels",
                {"types": types, "exclude_archived": "false", "limit": 200},
                receive, progress, "inventory")


def require_owner_in_group(conversation, owner):
    """A group conversation must contain the person who authorized the export.

    The membership job is saved as done before this is known, so a resumed run, which skips
    a finished job, has to make the check again from the saved members.
    """
    if conversation["type"] == "Group Direct Message" and owner not in conversation["members"]:
        raise RuntimeError("authorized owner is not in the returned group DM membership")


def members(api, state, conversation, owner, progress):
    cid = conversation["id"]
    job = "members:" + cid
    if state.job(job).get("done"):
        require_owner_in_group(conversation, owner)
        return
    if conversation["type"] == "Direct Message":
        peer = conversation["user_id"]
        if not peer:
            raise ValueError("direct message has no source participant")
        conversation["members"] = sorted({owner, peer})
        with state.transaction():
            save_members(state, conversation)
            state.save_job(job, {"done": True})
        return
    def receive(rows):
        if any(not isinstance(uid, str) for uid in rows):
            raise ValueError("invalid conversation membership")
        conversation["members"] = sorted(set(conversation["members"]).union(rows))
        save_members(state, conversation)
    try:
        fetch_pages(api, state, job, "conversations.members", "members",
                    {"channel": cid, "limit": 200}, receive, progress, "members")
    except SlackAPIError as error:
        if error.code not in INACCESSIBLE:
            raise
        with state.transaction():
            conversation["membership_status"] = "unavailable"
            state.issue("members_unavailable", cid, reason=error.code)
            state.conversation(conversation)
            state.save_job(job, {"done": True})
    require_owner_in_group(conversation, owner)


def save_members(state, conversation):
    for uid in conversation["members"]:
        state.actor(uid)
    state.conversation(conversation)


def receive_messages(state, rows, cid, owner, origin, cutoff):
    for row in rows:
        if timestamp_key(row["ts"]) <= timestamp_key(cutoff):
            state.add_message(normalize(cid, row, owner, origin))


def collect_histories(api, state, owner, origin, cutoff, progress):
    for conversation in state.conversations():
        progress.check()
        members(api, state, conversation, owner, progress)
        cid = conversation["id"]
        job = "history:" + cid
        def receive(rows):
            receive_messages(state, rows, cid, owner, origin, cutoff)
        try:
            fetch_pages(api, state, job, "conversations.history", "messages",
                        {"channel": cid, "latest": cutoff, "inclusive": "true", "limit": 200},
                        receive, progress, "history")
        except SlackAPIError as error:
            if error.code not in INACCESSIBLE:
                raise
            with state.transaction():
                state.issue("conversation_unavailable", cid, reason=error.code)
                state.save_job(job, {"done": True, "unavailable": error.code})
        reconcile_history_status(state, conversation, job)


def reconcile_history_status(state, conversation, job):
    reason = state.job(job).get("unavailable")
    cid = conversation["id"]
    with state.transaction():
        conversation["export_status"] = "unavailable" if reason else "complete"
        if reason:
            conversation["unavailable_reason"] = reason
            state.issue("conversation_unavailable", cid, reason=reason)
        else:
            conversation.pop("unavailable_reason", None)
            state.clear_issue("conversation_unavailable", cid)
        state.conversation(conversation)


def collect_threads(api, state, owner, origin, cutoff, progress, allow_partial):
    for job in state.pending_threads(recheck_cached=True):
        progress.check()
        _, cid, ts = job.split(":")
        if reuse_complete_thread(state, job, cid, ts, cutoff):
            progress.emit("threads", channel_id=cid, messages=state.count("messages"),
                          cached=True)
            continue
        def receive(rows):
            receive_messages(state, rows, cid, owner, origin, cutoff)
        try:
            fetch_pages(api, state, job, "conversations.replies", "messages",
                        {"channel": cid, "ts": ts, "latest": cutoff, "inclusive": "true", "limit": 200},
                        receive, progress, "threads")
        except SlackAPIError as error:
            if error.code not in INACCESSIBLE | {"thread_not_found"}:
                raise
            with state.transaction():
                state.issue("thread_unavailable", cid + "/" + ts, reason=error.code)
                state.save_job(job, {"done": True, "unavailable": error.code})
            if not allow_partial:
                state.reset_job(job)
                with state.transaction():
                    state.queue_job(job)
                raise RuntimeError("a source thread became unavailable; checkpoint retained") from None
        validate_thread(state, cid, ts, cutoff, allow_partial)


def validate_thread(state, cid, ts, cutoff, allow_partial):
    root = state.get_message(cid, ts)
    if root is None:
        mismatch = "missing_root"
    else:
        raw = root["slack_raw"]
        expected = raw.get("reply_count")
        latest = raw.get("latest_reply")
        actual = state.count("messages", " WHERE channel=? AND parent=? AND is_reply=1", (cid, ts))
        within_cutoff = not latest or timestamp_key(latest) <= timestamp_key(cutoff)
        mismatch = "reply_count_changed" if expected is not None and within_cutoff and expected != actual else None
    if mismatch:
        job = "thread:" + cid + ":" + ts
        state.reset_job(job)
        with state.transaction():
            state.issue("thread_incomplete", cid + "/" + ts, reason=mismatch)
            state.queue_job(job)
        if not allow_partial:
            raise RuntimeError("thread/reply completeness check failed; resume to re-read the source")
    else:
        with state.transaction():
            state.clear_issue("thread_incomplete", cid + "/" + ts)
            state.clear_issue("thread_unavailable", cid + "/" + ts)


def refreshed_reactions(api, source):
    record = json.loads(source["data"])
    try:
        page = api.call("reactions.get", channel=source["channel"],
                        timestamp=source["ts"], full="true")
    except SlackAPIError as error:
        if error.code not in {"message_not_found", "not_reactable"} | INACCESSIBLE:
            raise
        return record
    raw = {**record["slack_raw"], "reactions": page["message"].get("reactions", [])}
    refreshed = normalize(source["channel"], raw, "", "")
    refreshed["permalink"] = record["permalink"]
    return refreshed


def reaction_exceptions(record):
    return [{"name": item["name"], "count": item["count"], "known_actors": len(item["users"])}
            for item in record["reactions"] if not item["actors_complete"]]


def collect_reactions(api, state, progress):
    query = ("SELECT channel,ts,data FROM messages WHERE EXISTS "
             "(SELECT 1 FROM json_each(messages.data,'$.reactions') "
             "WHERE json_extract(value,'$.actors_complete')=0) ORDER BY channel,ts")
    for source in state.connection.execute(query):
        key = source["channel"] + "/" + source["ts"]
        job = "reactions:" + key
        if state.job(job).get("done"):
            continue
        record = refreshed_reactions(api, source)
        with state.transaction():
            state.add_message(record)
            incomplete = reaction_exceptions(record)
            if incomplete:
                state.issue("reaction_actors_incomplete", key, reactions=incomplete)
            state.save_job(job, {"done": True})
        progress.emit("reactions", messages=state.count("messages"))


def collect_profiles(api, state, progress):
    def receive(rows):
        for row in rows:
            if state.needs_profile(row["id"]):
                state.set_profile(profile(row))
    fetch_pages(api, state, "users", "users.list", "members", {"limit": 200},
                receive, progress, "users")
    for row in state.unresolved_actors():
        uid = row["id"]
        hint = json.loads(row["hint"] or "{}")
        result = resolve_profile(api, uid, hint)
        with state.transaction():
            state.set_profile(result)
            if result.get("profile_unavailable") and result["kind"] == "human":
                state.issue("user_profile_unavailable", uid)
        progress.emit("users", profiles=state.count("actors", " WHERE data IS NOT NULL"))
    with state.transaction():
        for row in state.connection.execute(
                "SELECT id FROM actors WHERE json_extract(data,'$.kind')='human' AND json_extract(data,'$.email')=''"):
            state.issue("user_email_unavailable", row[0])


def resolve_profile(api, uid, hint):
    if is_bot_id(uid):
        if not hint:
            try:
                hint = api.call("bots.info", bot=uid).get("bot", {})
            except SlackAPIError as error:
                if error.code not in UNKNOWN_PERSON:
                    raise
        return unavailable_profile(uid, kind="bot", name=hint.get("name"), raw=hint)
    try:
        return profile(api.call("users.info", user=uid)["user"])
    except SlackAPIError as error:
        if error.code not in UNKNOWN_PERSON:
            raise
        return unavailable_profile(uid)


def collect_emoji(api, state, progress):
    if state.get_meta("emoji") is not None:
        return
    try:
        emoji = api.call("emoji.list").get("emoji", {})
    except SlackAPIError as error:
        if error.code != "missing_scope":
            raise
        emoji = {}
        with state.transaction():
            state.issue("custom_emoji_scope_unavailable", "emoji")
    with state.transaction():
        state.set_meta("emoji", emoji)
    progress.emit("emoji", custom_emoji=len(emoji))
