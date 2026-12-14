"""Installed-package acceptance against a disposable native Mattermost server."""

from __future__ import annotations
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import time
import urllib.request
import zipfile
from PIL import Image
from slack_cli.archive_input import Archive
from slack_cli.importer import import_archive
from slack_cli.mm_api import Mattermost
from slack_cli.mmctl import ensure_mmctl
from slack_cli.migration_common import MigrationError
from native_oauth import public_oauth_profile, preserved_borrowed_session
from slack_cli.run_log import RunLog

ORIGIN = os.environ.get("NATIVE_MM_ORIGIN", "http://127.0.0.1:8065")
DECLARED_ORIGIN = os.environ.get("NATIVE_MM_DECLARED_ORIGIN", "https://migration.invalid")
WORKSPACE = "TNATIVE01"
BODY = b"original attachment bytes\x00\xff\n"


def public_request(path, payload=None):
    request = urllib.request.Request(
        ORIGIN + "/api/v4" + path,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "glide-slack-cli/0.2.0",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response), response.headers


def ready():
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        try:
            if public_request("/system/ping")[0]["status"] == "OK":
                return
        except (OSError, ValueError):
            pass
        time.sleep(1)
    raise AssertionError("native server readiness timeout")


def accounts():
    password = "Synthetic-native-acceptance-password-2026!"
    owner, _ = public_request(
        "/users",
        {"username": "owner", "email": "owner@example.test", "password": password},
    )
    member, _ = public_request(
        "/users",
        {"username": "member", "email": "member@example.test", "password": password},
    )
    _, headers = public_request(
        "/users/login", {"login_id": "owner", "password": password}
    )
    token = headers["Token"]
    client = Mattermost(ORIGIN, token)
    assert "system_admin" in client.me()["roles"].split()
    return client, token, owner, member


def emoji_bytes():
    output = io.BytesIO()
    Image.new("RGBA", (8, 8), (20, 170, 200, 255)).save(output, format="PNG")
    return output.getvalue()


def conversations():
    return [
        {
            "id": "CPUBLIC",
            "name": "general",
            "type": "Public Channel",
            "members": ["UOWNER", "UMEMBER", "UHISTORY"],
        },
        {
            "id": "CPRIVATE",
            "name": "private",
            "type": "Private Channel",
            "members": ["UOWNER", "UMEMBER"],
        },
        {
            "id": "DDIRECT",
            "type": "Direct Message",
            "user_id": "UHISTORY",
            "members": ["UMEMBER", "UHISTORY"],
        },
        {
            "id": "DGROUP",
            "name": "group",
            "type": "Group Direct Message",
            "members": ["UOWNER", "UMEMBER", "UHISTORY"],
        },
    ]


def messages(delta=False):
    rows = []
    for index, channel in enumerate(conversations()):
        ts = str(1700000000 + index * 10) + ".000001"
        row = {
            "channel_id": channel["id"],
            "ts": ts,
            "user_id": "UOWNER",
            "text": "Hello <@UMEMBER> *native*",
            "files": [{"id": "FFILE", "name": "native.bin"}],
            "reactions": [
                {
                    "name": "slack_test_pixel",
                    "count": 1,
                    "users": ["UMEMBER"],
                    "actors_complete": True,
                }
            ],
        }
        rows.append(row)
        rows.append(
            {
                "channel_id": channel["id"],
                "ts": str(1700000001 + index * 10) + ".000001",
                "thread_ts": ts,
                "is_thread_reply": True,
                "user_id": "UMEMBER",
                "text": "reply",
                "files": [],
                "reactions": [],
            }
        )
    rows.append(
        {
            "channel_id": "CPUBLIC",
            "ts": "1700000200.000001",
            "user_id": "UHISTORY",
            "text": "historical author",
            "files": [],
            "reactions": [],
        }
    )
    for row in rows:
        if row["channel_id"] == "DDIRECT":
            row["user_id"] = "UHISTORY" if row.get("is_thread_reply") else "UMEMBER"
    if delta:
        rows[0]["text"] += " edited with :slack_test_alias:"
        rows.append(
            {
                "channel_id": "DDIRECT",
                "ts": "1700000300.000001",
                "thread_ts": "1700000020.000001",
                "is_thread_reply": True,
                "user_id": "UMEMBER",
                "text": "later reply",
                "files": [],
                "reactions": [],
            }
        )
    return rows


def archive(path, delta=False):
    rows, picture = messages(delta), emoji_bytes()
    files = [
        {
            "file_id": "FFILE",
            "name": "native.bin",
            "available": True,
            "bytes": len(BODY),
            "sha256": hashlib.sha256(BODY).hexdigest(),
            "path": "slack-archive/files/FFILE/native.bin",
        }
    ]
    emoji = {
        "schema_version": 1,
        "emoji": [
            {
                "name": "slack_test_pixel",
                "available": True,
                "bytes": len(picture),
                "sha256": hashlib.sha256(picture).hexdigest(),
                "path": "slack-archive/emoji/pixel.png",
            },
            {
                "name": "slack_test_alias",
                "available": True,
                "alias": "slack_test_pixel",
            },
        ],
    }
    manifest = {
        "format": "slack-connector-text-archive",
        "format_version": 2,
        "workspace": {"id": WORKSPACE},
        "self": {"id": "UMEMBER"},
        "message_count": len(rows),
        "export_state": "complete",
        "binary_attachments_downloaded": True,
    }
    users = [
        {"id": "UOWNER", "email": "owner@example.test", "kind": "human"},
        {"id": "UMEMBER", "email": "member@example.test", "kind": "human"},
        {
            "id": "UHISTORY",
            "email": "history@example.test",
            "kind": "human",
            "real_name": "Historical person",
        },
    ]
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as target:
        values = {
            "manifest.json": manifest,
            "conversations.json": conversations(),
            "users.json": users,
            "attachments.json": {"schema_version": 1, "files": files},
            "emoji.json": emoji,
        }
        for name, value in values.items():
            target.writestr("slack-archive/" + name, json.dumps(value))
        target.writestr(
            "slack-archive/messages.jsonl",
            "".join(json.dumps(row) + "\n" for row in rows),
        )
        target.writestr(files[0]["path"], BODY)
        target.writestr("slack-archive/emoji/pixel.png", picture)


def inventory(client):
    owner = client.request("GET", "/users/username/member")
    channels = client.request("GET", "/users/" + owner["id"] + "/channels")
    posts = {}
    for channel in channels:
        for post in client.posts(channel["id"]):
            source = post.get("props", {}).get("chatapp_slack_import", {})
            if source.get("workspace_id") == WORKSPACE:
                key = (source["channel_id"], source["ts"])
                assert key not in posts, "duplicate source key"
                posts[key] = post
    return posts


def acceptance_with_client(root, log, client, owner, member):
    token = client.token
    binary = ensure_mmctl("12.1.1", cache=root / "native-client", progress=log.progress)
    source = root / "source.zip"
    archive(source)
    preview = import_archive(
        source,
        ORIGIN,
        token,
        team="slack-test",
        mmctl_binary=binary,
        execute=False,
        state_dir=root / "state",
        progress=log.progress,
    )
    first = import_archive(
        source,
        ORIGIN,
        token,
        team="slack-test",
        mmctl_binary=binary,
        expected_plan_digest=preview["plan_digest"],
        state_dir=root / "state",
        progress=log.progress,
    )
    assert first["status"] == "complete", first
    assert first["verification"]["attachment_references"] == 4
    assert first["verification"]["reaction_actors"] == 4
    before = inventory(client)
    assert len(before) == 9
    again = import_archive(
        source,
        ORIGIN,
        token,
        team="slack-test",
        mmctl_binary=binary,
        state_dir=root / "state",
        progress=log.progress,
    )
    assert again["messages_to_import"] == 0
    assert {key: p["id"] for key, p in inventory(client).items()} == {
        key: p["id"] for key, p in before.items()
    }
    updated = root / "delta.zip"
    archive(updated, delta=True)
    third = import_archive(
        updated,
        ORIGIN,
        token,
        local_socket=os.environ.get("NATIVE_MM_SOCKET"),
        team="slack-test",
        mmctl_binary=binary,
        state_dir=root / "state",
        progress=log.progress,
    )
    after = inventory(client)
    assert len(after) == 10 and third["verified_messages"] == 10
    assert all(after[key]["id"] == post["id"] for key, post in before.items())
    historical = next(
        user for user in client.users() if user["email"] == "history@example.test"
    )
    assert historical["delete_at"] > 0
    assert after[("CPUBLIC", "1700000000.000001")]["message"].endswith("native.bin")
    assert "edited with" in after[("CPUBLIC", "1700000000.000001")]["message"]
    assert third["source_updates"] == 1
    assert client.request("GET", "/users/" + owner["id"])["delete_at"] == 0
    assert client.request("GET", "/users/" + member["id"])["delete_at"] == 0
    for username in ("owner", "member"):
        _, headers = public_request(
            "/users/login",
            {
                "login_id": username,
                "password": "Synthetic-native-acceptance-password-2026!",
            },
        )
        Mattermost(ORIGIN, headers["Token"]).request("POST", "/users/logout", {})
    assert {key: post.get("file_ids", []) for key, post in before.items()} == {
        key: after[key].get("file_ids", []) for key in before
    }
    for channel in client.request("GET", "/users/" + owner["id"] + "/channels"):
        for post in client.posts(channel["id"]):
            assert not post.get("type", "").startswith(
                ("system_join_channel", "system_add_to_channel")
            ), post["type"]
    for original in ("slack_test_pixel", "slack_test_alias"):
        target = first["emoji"]["mapping"][original]
        assert client.request("GET", "/emoji/name/" + target)["name"] == target
    assert first["verification"]["emoji_images_hashed"] == 2
    return {
        "status": "passed",
        "target_version": preview["target_version"],
        "initial_messages": len(before),
        "after_delta_messages": len(after),
        "local_native_bypass": bool(os.environ.get("NATIVE_MM_SOCKET")),
        "administrator_reads_nonmember_direct_history": True,
        "source_edit_same_post_id": True,
        "passwords_and_file_ids_preserved": True,
        "join_messages": 0,
        "first": first["verification"],
        "replay": again["verification"],
    }


def rejected_import(root, log, owner, credential):
    try:
        with preserved_borrowed_session(ORIGIN, owner, credential) as client:
            import_archive(root / "source.zip", client.origin, client.token,
                           team="slack-test", state_dir=root / "state",
                           expected_plan_digest="0" * 64, progress=log.progress)
    except MigrationError as error:
        assert error.code == "import_plan_changed"
        return
    raise AssertionError("native failure fixture unexpectedly accepted a changed plan")


def acceptance(root, log):
    ready()
    admin, _, owner, member = accounts()
    try:
        with public_oauth_profile(admin, owner, DECLARED_ORIGIN) as (credential, proof):
            with preserved_borrowed_session(ORIGIN, owner, credential) as client:
                result = acceptance_with_client(root, log, client, owner, member)
                before_failure = {key: post["id"] for key, post in inventory(client).items()}
            proof["valid_after_success"] = True
            rejected_import(root, log, owner, credential)
            proof["valid_after_injected_failure"] = True
            with preserved_borrowed_session(ORIGIN, owner, credential) as client:
                assert before_failure == {
                    key: post["id"] for key, post in inventory(client).items()
                }
            proof["failure_preserved_existing_posts"] = True
            result["oauth"] = proof
        return result
    finally:
        admin.request("POST", "/users/logout", {})


def main():
    os.umask(0o077)
    if os.environ.get("NATIVE_RUN_UID"):
        uid = int(os.environ["NATIVE_RUN_UID"])
        os.setgroups([])
        os.setgid(uid)
        os.setuid(uid)
    output = Path(os.environ.get("NATIVE_REPORT_DIR", "native-artifacts"))
    output.mkdir(parents=True, exist_ok=True)
    with (
        RunLog("native-acceptance") as log,
        tempfile.TemporaryDirectory(
            dir=os.environ.get("NATIVE_SHARED_DIR")
        ) as temporary,
    ):
        result = acceptance(Path(temporary), log)
        (output / "acceptance.json").write_text(json.dumps(result, indent=2) + "\n")
        print(json.dumps(result))


if __name__ == "__main__":
    main()
