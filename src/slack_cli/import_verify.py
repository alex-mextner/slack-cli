"""Read back native import content, topology, reactions and original file bytes."""

from __future__ import annotations
from collections import Counter
import hashlib
from pathlib import PurePosixPath
from .import_bundle import source_key
from .import_target import verify_posts
from .migration_common import require, timestamp, native_emoji_name


def _verify_content(archive, row, post):
    require(post["create_at"] == timestamp(row["ts"])[1], "post_timestamp_mismatch")
    if row.get("_deferred_update"):
        return False
    metadata = post.get("props", {}).get("chatapp_slack_import", {})
    require(
        metadata.get("original_text_sha256")
        == hashlib.sha256(row["text"].encode()).hexdigest(),
        "post_source_content_mismatch",
    )
    require(not metadata.get("pending_native_update"), "native_post_update_incomplete")
    rendered = metadata.get("rendered_sha256")
    if rendered:
        require(
            rendered == hashlib.sha256(post["message"].encode()).hexdigest(),
            "post_rendered_content_mismatch",
        )
    return True


def _verify_reactions(client, archive, row, post, users):
    expected = set()
    for reaction in row.get("reactions", []):
        name = getattr(archive, "emoji_aliases", {}).get(
            reaction["name"], reaction["name"]
        )
        expected.update(
            (users[uid]["id"], native_emoji_name(name))
            for uid in reaction.get("users", [])
        )
    if not expected:
        return 0
    observed = client.request("GET", "/posts/" + post["id"] + "/reactions") or []
    actual = {(r["user_id"], r["emoji_name"]) for r in observed}
    require(
        expected <= actual,
        "native_reactions_missing",
        missing_count=len(expected - actual),
    )
    return len(expected)


def _verify_files(client, archive, row, post, cache):
    wanted = []
    for reference in row.get("files", []):
        item = archive.files.get(reference["id"], {})
        if item.get("available"):
            wanted.append(item)
    if not wanted:
        return 0
    actual = client.request("GET", "/posts/" + post["id"] + "/files/info") or []
    available = Counter()
    expected_pairs = {
        (PurePosixPath(item["path"]).name, item["bytes"]) for item in wanted
    }
    for target in actual:
        pair = (target["name"], target["size"])
        if pair not in expected_pairs:
            continue
        fid = target["id"]
        if fid not in cache:
            cache[fid] = client.binary_digest("/files/" + fid, target["size"])
        available[(target["name"], target["size"], cache[fid])] += 1
    for item in wanted:
        identity = (PurePosixPath(item["path"]).name, item["bytes"], item["sha256"])
        require(
            available[identity] > 0,
            "destination_attachment_missing_or_corrupt",
            file_id=item["file_id"],
        )
        available[identity] -= 1
    return len(wanted)


def _check_access(client, plan, users):
    actual = {row["user_id"] for row in client.members(plan["target_id"])}
    expected = {users[uid]["id"] for uid in plan["members"]}
    active = {users[uid]["id"] for uid in plan["members"] if not users[uid]["disabled"]}
    if plan["kind"] == "direct":
        require(actual == expected, "direct_access_mismatch")
    elif plan["type"] == "P":
        require(actual <= expected and active <= actual, "private_access_mismatch")
    else:
        require(active <= actual, "public_membership_missing")


def verify_access(client, plans, users):
    count = 0
    for plan in plans.values():
        require(
            plan.get("target_id"),
            "destination_channel_missing",
            channel_id=plan["source_id"],
        )
        if plan["kind"] == "channel" and plan.get("archived"):
            continue  # an archived channel takes no members, so there is no access to expect
        _check_access(client, plan, users)
        count += 1
    return count


def verify_import(client, archive, users, plans, posts, progress=None):
    messages = verify_posts(archive, users, plans, posts)
    content, references, reactions, cache = 0, 0, 0, {}
    for index, row in enumerate(archive.messages.values()):
        post = posts[source_key(archive.workspace, row)]
        current = _verify_content(archive, row, post)
        content += int(current)
        if current:
            references += _verify_files(client, archive, row, post, cache)
            reactions += _verify_reactions(client, archive, row, post, users)
        if progress and index % 200 == 0:
            progress(
                {
                    "stage": "verify",
                    "message": "Checking native history and attachment bytes",
                    "completed": index + 1,
                    "total": messages,
                    "status": "running",
                }
            )
    return {
        "messages": messages,
        "source_content": content,
        "authors": messages,
        "timestamps": messages,
        "thread_roots": sum(
            bool(r.get("is_thread_reply")) for r in archive.messages.values()
        ),
        "attachment_references": references,
        "attachment_files_hashed": len(cache),
        "reaction_actors": reactions,
        "conversation_access": verify_access(client, plans, users),
    }
