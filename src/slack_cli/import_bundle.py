"""Build a self-contained native Mattermost ZIP with verified attachment bytes."""

from __future__ import annotations
from collections import defaultdict
import copy
import hashlib
import json
import os
from pathlib import Path
import secrets
import tempfile
import zipfile
from .import_channels import channel_plans, channel_record
from .migration_common import (
    NATIVE_POST_LIMIT,
    canonical,
    require,
    timestamp,
    native_emoji_name,
    digest_file,
)
from .migration_render import render_post
from .import_emoji_target import scoped_catalog


def source_key(workspace, row):
    return (workspace, row["channel_id"], row["ts"])


def _attachment(row, archive, allow_missing):
    files, native = [], []
    for reference in row.get("files", []):
        fid = reference["id"]
        item = archive.files.get(
            fid,
            {
                "file_id": fid,
                "available": False,
                "unavailable_reason": "legacy_text_only",
            },
        )
        require(
            item.get("available") or allow_missing,
            "attachment_unavailable",
            file_id=fid,
        )
        files.append(
            {
                "id": fid,
                "name": reference.get("name"),
                "available": bool(item.get("available")),
                "sha256": item.get("sha256"),
                "bytes": item.get("bytes"),
            }
        )
        if item.get("available"):
            native.append({"path": item["path"].removeprefix("slack-archive/")})
    return files, native


def _reactions(row, users, ms, aliases=None):
    result = []
    for reaction in row.get("reactions", []):
        actors = reaction.get("users", [])
        require(
            len(set(actors)) <= reaction.get("count", 0),
            "reaction_actor_count_mismatch",
        )
        for actor in sorted(set(actors)):
            require(actor in users, "unmapped_reaction_actor")
            result.append(
                {
                    "user": users[actor]["username"],
                    "create_at": ms,
                    "emoji_name": native_emoji_name(
                        (aliases or {}).get(reaction["name"], reaction["name"])
                    ),
                }
            )
    return result


def _edited_ts(row):
    raw = row.get("slack_raw")
    edited = raw.get("edited") if isinstance(raw, dict) else None
    require((raw is None or isinstance(raw, dict)) and (edited is None or isinstance(edited, dict)),
            "invalid_slack_record", channel_id=row["channel_id"], ts=row["ts"])
    return edited.get("ts") if edited else None


def native_post(row, archive, users, channels, existing=None, allow_missing=False):
    require(row["user_id"] in users, "unmapped_message_author")
    channel = channels[row["channel_id"]]
    if channel["kind"] == "direct":
        require(
            row["user_id"] in channel["members"]
            or users[row["user_id"]].get("kind") in ("bot", "system"),
            "author_outside_direct_conversation",
        )
    limit = getattr(archive, "post_limit", NATIVE_POST_LIMIT)
    body, closed, empty, omitted = render_post(
        row, users, channels, getattr(archive, "emoji_aliases", {}), limit
    )
    require(
        len(body) <= limit,
        "message_exceeds_native_limit",
        channel_id=row["channel_id"],
        ts=row["ts"],
    )
    ms = timestamp(row["ts"])[1]
    files, attachments = _attachment(row, archive, allow_missing)
    metadata = {
        "version": 2,
        "workspace_id": archive.workspace,
        "archive_sha256": archive.sha256,
        "record_sha256": row["_record_sha256"],
        "channel_id": row["channel_id"],
        "ts": row["ts"],
        "source_ts": row["ts"],
        "user_id": row["user_id"],
        "thread_ts": row.get("thread_ts") if row.get("is_thread_reply") else None,
        "original_text_sha256": hashlib.sha256(row["text"].encode()).hexdigest(),
        "rendered_sha256": hashlib.sha256(body.encode()).hexdigest(),
        "reaction_observations": row.get("reactions", []),
        "files": files,
        "permalink": row.get("permalink"),
        "empty_message_placeholder": empty,
        "closed_truncated_code_fence": closed,
    }
    if omitted:
        metadata["omitted_characters"] = omitted
    if existing:
        old = existing.get("props", {}).get("chatapp_slack_import", {})
        if row.get("_deferred_update"):
            metadata = copy.deepcopy(old)
            attachments = []
        # Native import uses time+body for its update path. Retain the already
        # imported representation while enriching files, replies and provenance.
        body, ms = existing["message"], existing["create_at"]
        if not row.get("_deferred_update"):
            metadata["rendered_sha256"] = hashlib.sha256(body.encode()).hexdigest()
    post = {
        "user": users[row["user_id"]]["username"],
        "message": body,
        "create_at": ms,
        "props": {
            **(existing.get("props", {}) if existing else {}),
            "chatapp_slack_import": metadata,
        },
    }
    if attachments:
        post["attachments"] = attachments
    reactions = _reactions(row, users, ms, getattr(archive, "emoji_aliases", {}))
    if reactions:
        post["reactions"] = reactions
    edited = _edited_ts(row)
    if edited:
        post["edit_at"] = timestamp(edited)[1]
    require(
        len(json.dumps(post["props"], ensure_ascii=True)) <= 800000,
        "source_metadata_exceeds_native_limit",
    )
    return post


def user_records(users, channels):
    for uid, user in sorted(users.items()):
        if not user["new"]:
            continue
        teams = defaultdict(list)
        for channel in channels.values():
            if channel["kind"] == "channel" and uid in channel["members"] and not channel.get("archived"):
                teams[channel["team"]].append(
                    {"name": channel["name"], "roles": "channel_user"}
                )
        record = {
            "username": user["username"],
            "email": user["email"],
            "nickname": user["display_name"],
            "password": secrets.token_urlsafe(48),
            "delete_at": 1,
            "roles": "system_user",
        }
        if teams:
            record["teams"] = [
                {"name": name, "roles": "team_user", "channels": members}
                for name, members in sorted(teams.items())
            ]
        yield {"type": "user", "user": record}


def _channel_posts(archive, rows, users, channels, existing, allow_missing):
    children, posts, identities = defaultdict(list), {}, set()
    for row in rows:
        old = existing.get(source_key(archive.workspace, row))
        post = native_post(row, archive, users, channels, old, allow_missing)
        identity = (post["create_at"], post["message"])
        require(
            identity not in identities,
            "native_timestamp_identity_collision",
            channel_id=row["channel_id"],
            ts=row["ts"],
        )
        identities.add(identity)
        posts[row["ts"]] = post
        if row.get("is_thread_reply"):
            children[row["thread_ts"]].append(row["ts"])
    return posts, children


def _root_record(row, channel, posts, children, selected):
    cid, ts = row["channel_id"], row["ts"]
    if row.get("is_thread_reply"):
        return None
    wanted = (cid, ts) in selected or any(
        (cid, child) in selected for child in children[ts]
    )
    if not wanted:
        return None
    post = posts[ts]
    replies = [posts[child] for child in children[ts] if (cid, child) in selected]
    if replies:
        post["replies"] = replies
    if channel["kind"] == "direct":
        post["channel_members"] = channel["names"]
        return {"type": "direct_post", "direct_post": post}
    post.update(team=channel["team"], channel=channel["name"])
    return {"type": "post", "post": post}


def post_records(archive, users, channels, existing, allow_missing, selected=None):
    selected = set(archive.messages) if selected is None else set(selected)
    for cid, rows in sorted(archive.by_channel.items()):
        posts, children = _channel_posts(
            archive, rows, users, channels, existing, allow_missing
        )
        for row in rows:
            record = _root_record(row, channels[cid], posts, children, selected)
            if record is not None:
                yield record


def _cut_posts(records):
    """The posts that were cut to fit the limit: conversation, Slack time and what was omitted."""
    result = []
    for record in records:
        post = record.get("post") or record.get("direct_post") or {}
        for item in [post, *post.get("replies", [])]:
            metadata = item.get("props", {}).get("chatapp_slack_import", {})
            if metadata.get("omitted_characters"):
                result.append({"channel_id": metadata["channel_id"], "ts": metadata["ts"],
                               "omitted_characters": metadata["omitted_characters"]})
    return result


def validate_native_posts(archive, users, channels, existing=None):
    """Materialize each source post through exactly the native serializer used by the bundle,
    including newly exported posts, before any destination write; return how many there are
    and which of them had to be cut to fit the limit."""
    count, cut = 0, []
    for record in post_records(
        archive, users, channels, existing or {}, allow_missing=True
    ):
        post = record.get("post") or record["direct_post"]
        count += 1 + len(post.get("replies", []))
        cut.extend(_cut_posts([record]))
    require(count == len(archive.messages), "native_serialization_count_mismatch")
    return count, cut


def _zip_info(name):
    info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
    info.external_attr = 0o100600 << 16
    info.compress_type = zipfile.ZIP_DEFLATED
    return info


def _copy_attachment(archive, destination, item):
    digest, length = hashlib.sha256(), 0
    name = "data/" + item["path"].removeprefix("slack-archive/")
    with (
        archive.zip.open(item["path"]) as source,
        destination.open(_zip_info(name), "w", force_zip64=True) as target,
    ):
        for block in iter(lambda: source.read(1024 * 1024), b""):
            target.write(block)
            digest.update(block)
            length += len(block)
    require(
        length == item["bytes"], "attachment_size_mismatch", file_id=item["file_id"]
    )
    require(
        digest.hexdigest() == item["sha256"],
        "attachment_digest_mismatch",
        file_id=item["file_id"],
    )


def _records(
    archive, users, channels, existing, allow_missing, selected, create_team, assets
):
    records = [{"type": "version", "version": 1}]
    records.extend(
        {"type": "emoji", "emoji": {"name": item["name"], "image": item["path"]}}
        for item in assets
    )
    if create_team:
        team = next(
            (c["team"] for c in channels.values() if c["kind"] == "channel"), None
        )
        if team:
            records.append(
                {
                    "type": "team",
                    "team": {
                        "name": team,
                        "display_name": team,
                        "type": "I",
                        "allow_open_invite": False,
                    },
                }
            )
    records.extend(
        channel_record(channel)
        for channel in channels.values()
        if channel["kind"] == "channel"
    )
    records.extend(user_records(users, channels))
    records.extend(
        channel_record(channel)
        for channel in channels.values()
        if channel["kind"] == "direct"
    )
    records.extend(
        post_records(archive, users, channels, existing, allow_missing, selected)
    )
    return records


def _attachment_paths(records):
    references = set()
    for row in records:
        post = row.get("post") or row.get("direct_post") or {}
        for item in [post] + post.get("replies", []):
            references.update(f["path"] for f in item.get("attachments", []))
    return references


def _write_data(archive, destination, assets, references):
    for emoji in assets:
        destination.writestr(_zip_info("data/" + emoji["path"]), emoji["data"])
    for item in archive.files.values():
        if (
            item.get("available")
            and item["path"].removeprefix("slack-archive/") in references
        ):
            _copy_attachment(archive, destination, item)


def _write_native(
    archive, output, users, channels, existing, allow_missing, selected, create_team
):
    if hasattr(archive, "target_emoji_assets"):
        assets, aliases = archive.target_emoji_assets, archive.emoji_aliases
    else:
        # Offline: no destination to ask, so every image is written under its scoped name.
        assets, aliases = scoped_catalog(archive)
        archive.emoji_aliases = aliases
    records = _records(
        archive, users, channels, existing, allow_missing, selected, create_team, assets
    )
    references = _attachment_paths(records)
    with zipfile.ZipFile(output, "w", allowZip64=True) as destination:
        raw = "".join(canonical(row) + "\n" for row in records).encode()
        destination.writestr(_zip_info("import.jsonl"), raw)
        _write_data(archive, destination, assets, references)
    cut = _cut_posts(records)
    return {
        "lines": len(records),
        "attachments": len(references),
        "custom_emoji": len(assets),
        "builtin_emoji_aliases": aliases,
        **({"truncated_messages": cut} if cut else {}),
    }


def write_bundle(
    archive,
    output,
    users,
    team="glide-vc",
    existing=None,
    allow_missing=False,
    selected=None,
    channels=None,
    create_team=False,
):
    output = Path(output)
    require(not output.exists(), "output_already_exists")
    channels = channels or channel_plans(archive, users, team)
    descriptor, temp = tempfile.mkstemp(
        prefix=".mattermost-", suffix=".zip", dir=output.parent
    )
    os.close(descriptor)
    try:
        counts = _write_native(
            archive,
            temp,
            users,
            channels,
            existing or {},
            allow_missing,
            selected,
            create_team,
        )
        archive.unchanged()
        os.link(temp, output)
    finally:
        Path(temp).unlink(missing_ok=True)
    return {
        "path": str(output),
        "sha256": digest_file(output),
        "bytes": output.stat().st_size,
        **counts,
    }
