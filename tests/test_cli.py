import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
import zipfile
from unittest.mock import patch
from slack_cli.archive_input import inspect_archive
from slack_cli.direct import convert
from slack_cli.export_records import normalize
from slack_cli.exporter import Slack, manifest


class TestCLI(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.base = Path(self.d.name)
        self.source = self.base / "source.zip"
        self.output = self.base / "out.zip"
        self.map = self.base / "identities.json"
        self.plan = {
            "workspace_id": "TEXAMPLE1",
            "owner_slack_id": "UOWNER01",
            "users": {"UOWNER01": "owner", "UMEMBER1": "member"},
        }
        self.map.write_text(json.dumps(self.plan))
        self.m = {
            "format": "slack-connector-text-archive",
            "format_version": 1,
            "workspace": {"id": "TEXAMPLE1"},
            "self": {"id": "UOWNER01"},
            "message_count": 2,
        }
        self.c = [
            {
                "id": "DPAIR001",
                "type": "Direct Message",
                "user_id": "UMEMBER1",
                "archive_unique_message_count": 2,
            }
        ]
        self.rows = [
            {
                "channel_id": "DPAIR001",
                "ts": "1700000000.000001",
                "user_id": "UOWNER01",
                "text": "*Hello*",
                "is_thread_reply": False,
                "thread_ts": None,
                "files": [],
                "reactions": [],
            },
            {
                "channel_id": "DPAIR001",
                "ts": "1700000001.000001",
                "user_id": "UMEMBER1",
                "text": "reply",
                "is_thread_reply": True,
                "thread_ts": "1700000000.000001",
                "files": [],
                "reactions": [],
            },
        ]
        self.write()

    def tearDown(self):
        self.d.cleanup()

    def write(self):
        with zipfile.ZipFile(self.source, "w") as z:
            for n, d in [
                ("manifest.json", self.m),
                ("conversations.json", self.c),
                ("users.json", []),
            ]:
                z.writestr("slack-archive/" + n, json.dumps(d))
            z.writestr(
                "slack-archive/messages.jsonl",
                "".join(json.dumps(x) + "\n" for x in self.rows),
            )

    def test_inspect(self):
        self.assertEqual(inspect_archive(self.source)["messages"], 2)
        self.assertEqual(inspect_archive(self.source)["replies"], 1)

    def test_convert(self):
        with contextlib.redirect_stdout(io.StringIO()):
            convert(self.source, self.map, self.output)
        with zipfile.ZipFile(self.output) as z:
            records = [json.loads(x) for x in z.read("import.jsonl").splitlines()]
        self.assertEqual(
            [x["type"] for x in records], ["version", "direct_channel", "direct_post"]
        )
        p = records[-1]["direct_post"]
        self.assertEqual(p["channel_members"], ["member", "owner"])
        self.assertEqual(p["replies"][0]["user"], "member")
        self.assertEqual(p["create_at"], 1700000000000)
        with self.assertRaises(ValueError):
            convert(self.source, self.map, self.output)

    def test_wrong_owner(self):
        self.plan["owner_slack_id"] = "UMEMBER1"
        self.map.write_text(json.dumps(self.plan))
        with self.assertRaises(ValueError):
            convert(self.source, self.map, self.output)
        self.assertFalse(self.output.exists())

    def test_unmapped_author(self):
        self.rows[1]["user_id"] = "UUNKNOWN1"
        self.write()
        with self.assertRaises(ValueError):
            convert(self.source, self.map, self.output)

    def test_missing_thread(self):
        self.rows[1]["thread_ts"] = "1700000999.000000"
        self.write()
        with self.assertRaises(ValueError):
            inspect_archive(self.source)

    def test_attachments_fail_closed(self):
        self.rows[0]["files"] = [
            {
                "id": "FFILE01",
                "name": "test.txt",
                "mimetype": "text/plain",
                "size_rendered": "3",
            }
        ]
        self.write()
        with self.assertRaises(ValueError):
            convert(self.source, self.map, self.output)
        self.assertFalse(self.output.exists())

    def test_scope(self):
        self.c[0]["type"] = "Public Channel"
        self.write()
        with self.assertRaises(ValueError):
            convert(self.source, self.map, self.output)

    def test_manifest(self):
        self.assertTrue(
            all(
                x.endswith((":read", ":history")) or x == "users:read.email"
                for x in manifest()["oauth_config"]["scopes"]["user"]
            )
        )
        with self.assertRaises(ValueError):
            Slack("xoxc-not-a-user-grant")

    def test_repeated_cursor(self):
        api = Slack("xoxp-synthetic")
        with patch.object(
            api,
            "call",
            return_value={
                "messages": [],
                "response_metadata": {"next_cursor": "again"},
            },
        ):
            with self.assertRaises(RuntimeError):
                list(api.pages("conversations.history", "messages"))

    def test_normalize(self):
        r = normalize(
            "DPAIR001",
            {"ts": "1700000001.000001", "user": "UOWNER01", "text": "hello"},
            "UOWNER01",
            "https://synthetic.slack.com",
        )
        self.assertEqual(r["user_id"], "UOWNER01")
        self.assertFalse(r["is_thread_reply"])


if __name__ == "__main__":
    unittest.main()
