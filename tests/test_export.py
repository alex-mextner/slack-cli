"""Synthetic acceptance checks for the resumable v2 archive contract."""
import hashlib
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import zipfile
from slack_cli import exporter
from slack_cli.export_records import normalize

ROOT = "1700000000.000001"
REPLY = "1700000001.000001"
BODY = b"actual attachment bytes\x00\xff"
FILE = {"id": "FFILE01", "name": "../photo.bin", "size": len(BODY),
        "mimetype": "application/octet-stream", "mode": "hosted",
        "url_private": "https://files.slack.com/files-pri/TEXAMPLE1-FFILE01/photo.bin"}

class FakeResponse(io.BytesIO):
    def __init__(self, body, status=200, headers=None):
        super().__init__(body)
        self.status = status
        self.headers = headers or {"Content-Length": str(len(body)), "ETag": '"fixture"'}
    def getcode(self):
        return self.status

class FixtureAPI:
    def __init__(self):
        self.calls = []
        self.downloads = 0
        self.owner = "UOWNER01"
        self.fail_next_history = False
        self.root = {"ts": ROOT, "user": self.owner, "text": "hello <@UMEMBER1>",
                     "reply_count": 1, "latest_reply": REPLY, "files": [FILE],
                     "reactions": [{"name": "thumbsup", "count": 2, "users": [self.owner]}]}
        self.reply = {"ts": REPLY, "thread_ts": ROOT, "user": "UMEMBER1",
                      "text": "reply", "files": [FILE]}
    def call(self, method, **params):
        self.calls.append((method, params))
        if method == "auth.test":
            return {"ok": True, "team_id": "TEXAMPLE1", "user_id": self.owner,
                    "url": "https://synthetic.slack.com/"}
        if method == "conversations.list":
            return {"ok": True, "channels": [
                {"id": "CARCHIVE", "name": "archived", "is_archived": True},
                {"id": "DGROUP01", "name": "group", "is_mpim": True}]}
        if method == "conversations.members":
            return {"ok": True, "members": [self.owner, "UMEMBER1"]}
        if method == "conversations.history":
            return self.history_page(params)
        if method == "conversations.replies":
            return {"ok": True, "messages": [self.root, self.reply]}
        if method == "reactions.get":
            return {"ok": True, "message": self.root}
        if method == "users.list":
            return {"ok": True, "members": [
                {"id": self.owner, "name": "owner", "profile": {"real_name": "Owner",
                 "display_name": "Owner", "email": "owner@example.invalid"}},
                {"id": "UMEMBER1", "name": "member", "profile": {"real_name": "Member",
                 "email": "member@example.invalid"}}]}
        if method == "files.info":
            return {"ok": True, "file": FILE}
        if method == "emoji.list":
            return {"ok": True, "emoji": {"wave": "alias:wave"}}
        raise AssertionError((method, params))
    def history_page(self, params):
        if params["channel"] == "DGROUP01":
            return {"ok": True, "messages": []}
        if params.get("cursor") == "history-page-2":
            if self.fail_next_history:
                self.fail_next_history = False
                raise RuntimeError("simulated interruption")
            return {"ok": True, "messages": []}
        return {"ok": True, "messages": [self.root],
                "response_metadata": {"next_cursor": "history-page-2"}}

    def open_file(self, url, headers=None):
        self.downloads += 1
        return FakeResponse(BODY)
    def checkpoint(self):
        return None

class TestExport(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.output = self.base / "archive.zip"
        self.api = FixtureAPI()
    def tearDown(self):
        self.tmp.cleanup()
    def run_export(self, **kwargs):
        with patch.object(exporter, "Slack", return_value=self.api):
            return exporter.export("TEXAMPLE1", "all", self.output,
                                   token="xoxp-synthetic", **kwargs)
    def read(self):
        with zipfile.ZipFile(self.output) as archive:
            return (json.loads(archive.read("slack-archive/manifest.json")),
                    json.loads(archive.read("slack-archive/conversations.json")),
                    json.loads(archive.read("slack-archive/users.json")),
                    [json.loads(line) for line in archive.read("slack-archive/messages.jsonl").splitlines()],
                    json.loads(archive.read("slack-archive/attachments.json")),
                    {name: archive.read(name) for name in archive.namelist()
                     if name.startswith("slack-archive/files/")})
    def test_complete_binary_archive_preserves_source(self):
        report = self.run_export()
        manifest, conversations, users, messages, attachments, binaries = self.read()
        self.assertEqual(manifest["format_version"], 2)
        self.assertEqual(report["messages"], 2)
        self.assertEqual(report["sha256"], hashlib.sha256(self.output.read_bytes()).hexdigest())
        self.assertTrue(manifest["binary_attachments_downloaded"])
        self.assertEqual(len(binaries), 1)
        item = attachments["files"][0]
        self.assertTrue(item["available"])
        self.assertEqual(item["sha256"], hashlib.sha256(BODY).hexdigest())
        self.assertEqual(binaries[item["path"]], BODY)
        self.assertNotIn("..", Path(item["path"]).parts)
        self.assertEqual(self.api.downloads, 1)
        self.assertTrue(conversations[0]["is_archived"])
        self.assertEqual(conversations[1]["type"], "Group Direct Message")
        self.assertEqual(conversations[1]["members"], ["UMEMBER1", "UOWNER01"])
        self.assertEqual(users[1]["email"], "owner@example.invalid")
        self.assertEqual(messages[1]["thread_ts"], ROOT)
        self.assertEqual(messages[0]["reactions"][0]["users"], ["UOWNER01"])
        self.assertFalse(messages[0]["reactions"][0]["actors_complete"])
        self.assertEqual(manifest["export_state"], "complete_with_exceptions")
    def test_resume_keeps_completed_pages_and_checks_owner(self):
        self.api.fail_next_history = True
        with self.assertRaisesRegex(RuntimeError, "simulated interruption"):
            self.run_export()
        self.assertFalse(self.output.exists())
        self.api.owner = "UDIFFERENT"
        with self.assertRaisesRegex(ValueError, "identity|owner"):
            self.run_export()
        self.api.owner = "UOWNER01"
        self.run_export()
        self.assertEqual(len(self.read()[3]), 2)
        first_pages = [(m, p) for m, p in self.api.calls if m == "conversations.history"
                       and p["channel"] == "CARCHIVE" and not p.get("cursor")]
        self.assertEqual(len(first_pages), 1)
    def test_cancel_retains_checkpoint_and_can_resume(self):
        cancelled = threading.Event()
        def on_progress(event):
            if event["stage"] == "history" and event.get("messages", 0):
                cancelled.set()
        with self.assertRaisesRegex(RuntimeError, "[Cc]ancel"):
            self.run_export(progress=on_progress, cancel=cancelled)
        self.assertFalse(self.output.exists())
        self.run_export()
        self.assertEqual(len(self.read()[3]), 2)
    def test_missing_reply_is_not_silent_success(self):
        self.api.root["reply_count"] = 2
        with self.assertRaisesRegex(RuntimeError, "thread|repl"):
            self.run_export()
        self.assertFalse(self.output.exists())
    def test_thread_completeness_failure_can_be_resumed(self):
        self.api.root["reply_count"] = 2
        with self.assertRaisesRegex(RuntimeError, "thread|repl"):
            self.run_export()
        self.api.root["reply_count"] = 1
        self.run_export()
        attempts = [m for m, _ in self.api.calls if m == "conversations.replies"]
        self.assertEqual(len(attempts), 2)
        self.assertNotIn("thread_incomplete", self.read()[0]["exceptions_by_kind"])
    def test_emoji_source_url_is_part_of_cache_revision(self):
        from slack_cli.export_files import metadata_revision
        old = {"id": "emoji:hello", "source": "https://emoji.slack-edge.com/T/hello/old.png"}
        new = {**old, "source": "https://emoji.slack-edge.com/T/hello/new.png"}
        self.assertNotEqual(metadata_revision(old), metadata_revision(new))
    def test_external_file_is_explicitly_unavailable(self):
        original_call = self.api.call
        def call(method, **params):
            if method == "files.info":
                return {"ok": True, "file": {**FILE, "is_external": True,
                        "url_private": "https://external.invalid/file"}}
            return original_call(method, **params)
        self.api.call = call
        self.run_export()
        item = self.read()[4]["files"][0]
        self.assertFalse(item["available"])
        self.assertEqual(item["unavailable_reason"], "external_link_not_hosted_by_slack")
        self.assertEqual(self.api.downloads, 0)
    def test_download_resumes_a_verified_range_after_cancel(self):
        from slack_cli.export_api import ExportCancelled, Progress
        from slack_cli.export_files import transfer
        data = b"x" * (1024 * 1024 + 17)
        target = self.base / "range.bin"
        event = threading.Event()
        requested_ranges = []
        def opener(url, headers=None):
            offset = int(headers["Range"][6:-1]) if headers and "Range" in headers else 0
            requested_ranges.append(offset)
            fields = {"Content-Length": str(len(data) - offset), "ETag": '"stable"'}
            if offset:
                fields["Content-Range"] = f"bytes {offset}-{len(data)-1}/{len(data)}"
            return FakeResponse(data[offset:], 206 if offset else 200, fields)
        def progress(fields):
            if fields.get("bytes", 0) >= 1024 * 1024:
                event.set()
        info = {"id": "FRANGE01", "size": len(data)}
        with self.assertRaises(ExportCancelled):
            transfer(opener, "https://files.slack.com/f", target, info, Progress(progress, event))
        self.assertFalse(target.exists())
        size, digest = transfer(opener, "https://files.slack.com/f", target, info, Progress())
        self.assertEqual(requested_ranges, [0, 1024 * 1024])
        self.assertEqual(size, len(data))
        self.assertEqual(digest, hashlib.sha256(data).hexdigest())
    def test_redirect_never_forwards_token_outside_slack(self):
        from urllib.error import HTTPError
        from slack_cli.export_api import FileUnavailable
        api = exporter.Slack("xoxp-synthetic")
        calls = []
        class Opener:
            def open(self, request, timeout):
                calls.append(request)
                raise HTTPError(request.full_url, 302, "redirect",
                                {"Location": "https://external.invalid/file"}, None)
        api._opener = Opener()
        with self.assertRaises(FileUnavailable):
            api.open_file("https://files.slack.com/file")
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0].full_url.startswith("https://files.slack.com/"))

    def test_external_file_never_receives_slack_credentials(self):
        from slack_cli.export_files import validate_file_url
        for url in ("http://files.slack.com/f", "https://files.slack.com.evil.invalid/f",
                    "https://files.slack.com@evil.invalid/f", "https://127.0.0.1/f"):
            with self.assertRaises(ValueError):
                validate_file_url(url)
    def test_rotated_user_token_provider_is_supported(self):
        self.assertIsNotNone(exporter.Slack(lambda: "xoxe.xoxp-synthetic"))
        with self.assertRaises(ValueError):
            exporter.Slack("xoxb-synthetic")
    def test_bot_and_system_authors_are_explicit(self):
        bot = normalize("CARCHIVE", {"ts": ROOT, "bot_id": "BBOT001",
                                 "text": "bot"}, "UOWNER01", "https://synthetic.slack.com")
        event = normalize("CARCHIVE", {"ts": ROOT, "subtype": "channel_join"},
                                   "UOWNER01", "https://synthetic.slack.com")
        self.assertEqual(bot["user_id"], "BBOT001")
        self.assertEqual(event["user_id"], "SLACK_SYSTEM")

if __name__ == "__main__":
    unittest.main()
