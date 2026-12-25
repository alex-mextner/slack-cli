"""Offline, explicitly mapped existing-user direct-message conversion."""

from __future__ import annotations
from pathlib import Path
from .archive_input import Archive
from .import_bundle import write_bundle
from .import_channels import channel_plans
from .import_identity import load_mapping, USERNAME
from .migration_common import require
from .slack_identity import is_bot_id, user_kind


def convert(archive, identities, output, allow_missing_attachments=False):
    with Archive(archive) as source:
        mapping = load_mapping(identities, source)
        require(source.owner in mapping, "owner_identity_missing")
        require(
            all(
                c["type"] in ("Direct Message", "Group Direct Message")
                for c in source.conversations.values()
            ),
            "offline_conversion_requires_direct_archive",
        )
        users, names = {}, set()
        for uid, row in mapping.items():
            require(isinstance(row, dict), "invalid_identity_map")
            username = row.get("username", "")
            require(
                isinstance(username, str) and USERNAME.fullmatch(username) and username not in names,
                "invalid_or_ambiguous_identity_map",
            )
            names.add(username)
            users[uid] = {
                "slack_id": uid,
                "username": username,
                "id": row.get("target_existing_user_id"),
                "new": False,
                "disabled": False,
                "kind": user_kind(uid, is_bot=is_bot_id(uid)),
            }
        require(
            all(row["user_id"] in users for row in source.messages.values()),
            "unmapped_message_author",
        )
        channels = channel_plans(source, users, "glide-vc")
        require(all(plan["kind"] == "direct" for plan in channels.values()),
                "offline_group_requires_server")
        result = write_bundle(
            source, Path(output), users, allow_missing=allow_missing_attachments,
            channels=channels,
        )
        result.update(
            messages=len(source.messages),
            conversations=len(source.conversations),
            source_sha256=source.sha256,
        )
    return result
