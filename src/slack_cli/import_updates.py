"""Reviewable updates to historical posts, restricted to isolated local imports."""

from __future__ import annotations
import hashlib
from .import_bundle import native_post, source_key
from .migration_common import require, save_json
from .migration_render import translate, history_body


def _destination_edited(row, users, channels, before, metadata):
    known = metadata.get("rendered_sha256")
    if known:
        return known != hashlib.sha256(before["message"].encode()).hexdigest()
    legacy, _, _ = history_body(
        translate(row["text"], users, channels),
        row.get("reactions", []),
        row.get("files", []),
    )
    return before["message"] != legacy


def plan_updates(archive, users, channels, existing):
    updates, conflicts, equivalent = [], [], []
    for key, row in archive.messages.items():
        before = existing.get(source_key(archive.workspace, row))
        if not before:
            continue
        proposed = native_post(row, archive, users, channels, allow_missing=True)
        old = before.get("props", {}).get("chatapp_slack_import", {})
        text_changed = (
            old.get("original_text_sha256")
            != proposed["props"]["chatapp_slack_import"]["original_text_sha256"]
        )
        if before["message"] == proposed["message"]:
            if text_changed:
                equivalent.append(key)
            continue
        actual = hashlib.sha256(before["message"].encode()).hexdigest()
        if _destination_edited(row, users, channels, before, old):
            conflicts.append(
                {
                    "channel_id": key[0],
                    "ts": key[1],
                    "reason": "destination_post_edited"
                    if old.get("rendered_sha256")
                    else "legacy_post_requires_review",
                }
            )
            row["_deferred_update"] = True
            continue
        require(
            before["user_id"] == users[row["user_id"]]["id"], "update_author_mismatch"
        )
        updates.append(
            {
                "key": key,
                "post_id": before["id"],
                "expected_update_at": before.get("update_at"),
                "before_message_sha256": actual,
                "before": before,
                "after": proposed,
                "kind": "legacy_representation"
                if old.get("version", 1) == 1
                else "source_edit",
            }
        )
    return updates, conflicts, equivalent


def apply_updates(client, archive, updates, existing, run):
    require(client.native_socket, "post_updates_require_server_import")
    save_json(
        run / "post-update-journal.json", {"status": "prepared", "updates": updates}
    )
    completed = []
    for change in updates:
        before = client.request("GET", "/posts/" + change["post_id"])
        require(
            before.get("update_at") == change["expected_update_at"]
            and hashlib.sha256(before["message"].encode()).hexdigest()
            == change["before_message_sha256"],
            "destination_post_changed_during_import",
        )
        proposed = change["after"]
        # This client is attached to the isolated maintenance instance, which has
        # notifications disabled and is never the public serving instance.
        props = {**before.get("props", {}), **proposed["props"]}
        props["chatapp_slack_import"] = {
            **props["chatapp_slack_import"],
            "pending_native_update": True,
        }
        payload = {"message": proposed["message"], "props": props}
        updated = client.request("PUT", "/posts/" + before["id"] + "/patch", payload)
        key = (archive.workspace, *change["key"])
        existing[key] = updated
        completed.append(before["id"])
        save_json(
            run / "post-update-journal.json",
            {"status": "in_progress", "completed": completed, "updates": updates},
        )
    save_json(
        run / "post-update-journal.json",
        {"status": "complete", "completed": completed, "updates": updates},
    )
    return len(completed)
