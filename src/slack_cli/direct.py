"""Offline, explicitly mapped existing-user direct-message conversion."""

from __future__ import annotations
import json
from pathlib import Path
from .archive_input import Archive
from .import_bundle import write_bundle
from .import_identity import load_mapping, USERNAME
from .migration_common import require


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
            username = row.get("username", "")
            require(
                USERNAME.fullmatch(username) and username not in names,
                "invalid_or_ambiguous_identity_map",
            )
            names.add(username)
            users[uid] = {
                "slack_id": uid,
                "username": username,
                "id": row.get("target_existing_user_id"),
                "new": False,
                "disabled": False,
                "kind": "human",
            }
        require(
            all(row["user_id"] in users for row in source.messages.values()),
            "unmapped_message_author",
        )
        result = write_bundle(
            source, Path(output), users, allow_missing=allow_missing_attachments
        )
        result.update(
            messages=len(source.messages),
            conversations=len(source.conversations),
            source_sha256=source.sha256,
        )
    print(json.dumps(result))
    return result
