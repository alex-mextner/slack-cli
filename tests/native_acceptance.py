"""Installed-package acceptance against a disposable native Mattermost server."""

from __future__ import annotations
import base64
import hashlib
import io
import json
import os
import re
import sys
from pathlib import Path
import tempfile
import time
import urllib.request
from urllib.parse import urlencode
import zipfile
from PIL import Image
from slack_cli.archive_input import Archive
from slack_cli.importer import import_archive
from slack_cli.mm_api import Mattermost
from slack_cli.mmctl import ensure_mmctl
from slack_cli.migration_common import MigrationError, save_json
from native_memberships import (account_profiles, membership_inventory, notice_inventory, wait_notices)
from native_oauth import public_oauth_profile, preserved_borrowed_session
from native_operator import verify_operator_staging
from slack_cli.run_log import RunLog

ORIGIN = os.environ.get("NATIVE_MM_ORIGIN", "http://127.0.0.1:8065")
DECLARED_ORIGIN = os.environ.get("NATIVE_MM_DECLARED_ORIGIN", "https://migration.invalid")
WORKSPACE = "TNATIVE01"
PAGING_POSTS = 401
# Posts FIRST..LAST share one millisecond but keep distinct Slack timestamps. The first page
# of 200 posts ends inside this run however many newer system posts a channel holds (up to
# 29), so the importer has to carry the group across the page boundary.
EQUAL_MS_FIRST, EQUAL_MS_LAST = 190, 230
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
        {"id": "DSELF", "type": "Direct Message", "user_id": "UMEMBER", "members": ["UMEMBER"]},
    ]


def paging_messages():
    rows = []
    for index in range(PAGING_POSTS):
        micros = index * 1000
        if EQUAL_MS_FIRST <= index <= EQUAL_MS_LAST:
            micros = 200000 + index - EQUAL_MS_FIRST
        rows.append({"channel_id": "CPAGING", "ts": "1700001000." + str(micros).zfill(6),
                     "user_id": "UMEMBER", "text": "Native page boundary " + str(index),
                     "files": [], "reactions": []})
    return rows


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
        elif row["channel_id"] == "DSELF":
            row["user_id"] = "UMEMBER"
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
    rows.extend(paging_messages())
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
            "conversations.json": [*conversations(), {"id": "CPAGING", "name": "paging",
                "type": "Public Channel", "members": ["UOWNER", "UMEMBER"]}],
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


def verify_self_direct(client, member, posts, bundle):
    own = [post for key, post in posts.items() if key[0] == "DSELF"]
    assert len(own) == 2 and all(post["user_id"] == member["id"] for post in own)
    channel_ids = {post["channel_id"] for post in own}
    assert len(channel_ids) == 1
    assert {row["user_id"] for row in client.members(next(iter(channel_ids)))} == {member["id"]}
    with zipfile.ZipFile(bundle) as archive:
        rows = [json.loads(line) for line in archive.read("import.jsonl").splitlines()]
    assert any(row.get("direct_channel", {}).get("members") == ["member", "member"] for row in rows)


def page_boundary(client, channel_id):
    """What the destination holds at the end of its first page of 200 posts."""
    pages = []
    for page in (0, 1):
        query = urlencode({"page": page, "per_page": 200, "skipFetchThreads": "true",
                           "collapsedThreads": "false"})
        data = client.request("GET", "/channels/" + channel_id + "/posts?" + query)
        pages.append([data["posts"][post_id]["create_at"] for post_id in data["order"]])
    first, following = pages
    assert len(first) == 200, len(first)
    edge = first[-1]
    return {"create_at": edge, "posts_on_first_page": first.count(edge),
            "posts_on_next_page": following.count(edge)}


def straddling_boundary(client, plan):
    """Measured on the destination, not assumed: posts sharing a millisecond sit on both
    sides of the end of the first page, and every one of them was still imported."""
    paging = next(row for row in plan["channel_plan"] if row["source_id"] == "CPAGING")
    boundary = page_boundary(client, paging["target_id"])
    assert boundary["posts_on_first_page"] >= 1 and boundary["posts_on_next_page"] >= 1, boundary
    return boundary


def acceptance_with_client(root, log, client, owner, member):
    token = client.token
    account_ids = {owner["id"], member["id"]}
    profiles = account_profiles(client, account_ids)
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
    # The archive names existing accounts only by email, which anyone could have edited.
    assert [row["slack_id"] for row in preview["unconfirmed_identity_matches"]] == ["UMEMBER", "UOWNER"]
    try:
        import_archive(
            source, ORIGIN, token, team="slack-test", mmctl_binary=binary, execute=True,
            expected_plan_digest=preview["plan_digest"], state_dir=root / "state", progress=log.progress,
        )
    except MigrationError as error:
        assert error.code == "identity_match_unconfirmed", error.code
    else:
        raise AssertionError("email-only matches were imported without confirmation")
    first = import_archive(
        source,
        ORIGIN,
        token,
        team="slack-test",
        mmctl_binary=binary,
        execute=True,
        expected_plan_digest=preview["plan_digest"],
        confirm_identity_matches=True,
        state_dir=root / "state",
        progress=log.progress,
    )
    assert first["status"] == "complete", first
    assert first["verification"]["attachment_references"] == 5
    assert first["verification"]["reaction_actors"] == 5
    assert first["native_validation"]["status"] == "verified_existing_references"
    assert first["native_validation"]["compatibility"]["matched_errors"] > 0
    before = inventory(client)
    notices = wait_notices(client, "slack-test", first["membership_plan"]["expected_notices"])
    memberships = membership_inventory(client, "slack-test")
    assert account_profiles(client, account_ids) == profiles
    assert len(before) == 11 + PAGING_POSTS
    assert sum(key[0] == "CPAGING" for key in before) == PAGING_POSTS
    verify_self_direct(client, member, before, first["bundle"]["path"])
    settings = dict(team="slack-test", mmctl_binary=binary, confirm_identity_matches=True,
                    state_dir=root / "state", progress=log.progress)
    reviewed = import_archive(source, ORIGIN, token, **settings)
    again = import_archive(source, ORIGIN, token, execute=True,
                           expected_plan_digest=reviewed["plan_digest"], **settings)
    assert again["messages_to_import"] == 0
    assert again["membership_changes"] == 0
    boundary = straddling_boundary(client, again)
    assert set(notice_inventory(client, "slack-test")) == set(notices)
    assert membership_inventory(client, "slack-test") == memberships
    assert account_profiles(client, account_ids) == profiles
    assert {key: p["id"] for key, p in inventory(client).items()} == {
        key: p["id"] for key, p in before.items()
    }
    updated = root / "delta.zip"
    archive(updated, delta=True)
    settings["local_socket"] = os.environ.get("NATIVE_MM_SOCKET")
    reviewed = import_archive(updated, ORIGIN, token, **settings)
    third = import_archive(updated, ORIGIN, token, execute=True,
                           expected_plan_digest=reviewed["plan_digest"], **settings)
    after = inventory(client)
    assert len(after) == 12 + PAGING_POSTS and third["verified_messages"] == 12 + PAGING_POSTS
    assert all(after[key]["id"] == post["id"] for key, post in before.items())
    historical = next(
        user for user in client.users() if user["username"] == "slack-uhistory"
    )
    # The account the import creates never holds the person's real address.
    assert historical["email"].endswith("@slack-import.invalid") and historical["email"] != "history@example.test"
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
    assert third["membership_changes"] == 0
    assert set(notice_inventory(client, "slack-test")) == set(notices)
    assert membership_inventory(client, "slack-test") == memberships
    assert account_profiles(client, account_ids) == profiles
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
        "self_direct_messages": 2,
        "pagination_posts": PAGING_POSTS,
        "email_only_matches_refused_until_confirmed": True,
        "equal_millisecond_page_boundary": boundary,
        "equal_millisecond_page_boundary_preserved": True,
        "passwords_and_file_ids_preserved": True,
        "native_membership_notices": len(notices),
        "unexpected_native_notices": 0,
        "replay_additional_memberships_and_notices": 0,
        "account_auth_profile_and_preferences_preserved": True,
        "first": first["verification"],
        "replay": again["verification"],
    }


def rejected_import(root, log, owner, credential):
    try:
        with preserved_borrowed_session(ORIGIN, owner, credential) as client:
            import_archive(root / "source.zip", client.origin, client.token,
                           team="slack-test", state_dir=root / "state", execute=True,
                           expected_plan_digest="0" * 64, progress=log.progress)
    except MigrationError as error:
        assert error.code == "import_plan_changed"
        return
    raise AssertionError("native failure fixture unexpectedly accepted a changed plan")


def acceptance(root, log, secrets=None):
    ready()
    secrets = [] if secrets is None else secrets
    admin, token, owner, member = accounts()
    secrets.append(token)
    try:
        with public_oauth_profile(admin, owner, DECLARED_ORIGIN) as (credential, proof):
            secrets.append(credential["access_token"])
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


def _diagnostic_value(value, secrets):
    sensitive = {"password", "token", "accesstoken", "refreshtoken", "authtoken",
                 "clientsecret", "authorization"}
    if isinstance(value, dict):
        return {key: "[REDACTED]" if key.lower().replace("_", "") in sensitive
                else _diagnostic_value(item, secrets) for key, item in value.items()}
    if isinstance(value, list):
        return [_diagnostic_value(item, secrets) for item in value]
    if not isinstance(value, str):
        return value
    for secret in secrets:
        if secret:
            value = value.replace(secret, "[REDACTED]")
    value = re.sub(r'(?i)(Bearer\s+)[^\s"\']+', r'\1[REDACTED]', value)
    return re.sub(r'(?i)("(?:password|token|access_token|refresh_token|authToken|'
                  r'client_secret|authorization)"\s*:\s*)"[^"]*"',
                  r'\1"[REDACTED]"', value)


def _retain_diagnostic(source, destination, secrets, *, journal=False):
    if source.is_symlink() or not source.is_file():
        return {"status": "skipped", "reason": "not_regular"}
    with source.open("rb") as stream:
        raw = stream.read(4 * 1024 * 1024 + 1)
    if len(raw) > 4 * 1024 * 1024:
        return {"status": "skipped", "reason": "size_limit"}
    text = raw.decode("utf-8", errors="replace")
    if journal:
        value = {"text": text}
    else:
        try:
            value = json.loads(text)
        except ValueError:
            value = {"unparsed": text}
    save_json(destination, _diagnostic_value(value, secrets))
    return {"status": "retained", "file": destination.name}


def preserve_failure(root, output, log, error, secrets):
    directory = output / "failure"
    details = {}
    if isinstance(error, MigrationError):
        allowed = {"errors", "status", "count", "command", "field", "reason",
                   "job_id", "exit_code", "returncode", "report"}
        details = {key: value for key, value in error.details.items() if key in allowed}
    details = _diagnostic_value(details, secrets)
    if len(json.dumps(details)) > 8192:
        details = {"omitted": "size_limit"}
    failure = {"exception": type(error).__name__, "details": details, "reports": []}
    if isinstance(error, MigrationError):
        failure["code"] = _diagnostic_value(str(error.code)[:256], secrets)
    for index, source in enumerate(sorted(root.glob("state/**/reports/mmctl-*.json"))[:16]):
        destination = directory / "reports" / (str(index) + "-" + source.name)
        result = _retain_diagnostic(source, destination, secrets)
        failure["reports"].append(result)
    if log.path:
        failure["run_log"] = _retain_diagnostic(
            Path(log.path), directory / "run-log.json", secrets, journal=True)
    save_json(directory / "failure.json", failure)


def _run_with_evidence(root, output, operator_proof):
    secrets = ["Synthetic-native-acceptance-password-2026!"]
    log = RunLog("native-acceptance")
    try:
        with log:
            result = acceptance(root, log, secrets)
            result["operator_staging"] = operator_proof
            save_json(output / "acceptance.json", result)
            print(json.dumps(result))
    except BaseException as error:
        try:
            preserve_failure(root, output, log, error, secrets)
        except Exception as diagnostic_error:
            print("Native diagnostics could not be saved: " +
                  type(diagnostic_error).__name__, file=sys.stderr)
        raise
    finally:
        secrets.clear()


def main():
    os.umask(0o077)
    operator_proof = {"status": "not_run", "reason": "root_to_service_uid_not_requested"}
    if os.environ.get("NATIVE_RUN_UID"):
        uid = int(os.environ["NATIVE_RUN_UID"])
        operator_proof = verify_operator_staging(uid)
        os.setgroups([])
        os.setgid(uid)
        os.setuid(uid)
    output = Path(os.environ.get("NATIVE_REPORT_DIR", "native-artifacts"))
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=os.environ.get("NATIVE_SHARED_DIR")) as temporary:
        _run_with_evidence(Path(temporary), output, operator_proof)


if __name__ == "__main__":
    main()
