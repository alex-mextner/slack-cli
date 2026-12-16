"""Selected exports preserve explicit source IDs, private ACLs and resume binding."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

from slack_cli import cli, cli_actions, exporter
from slack_cli.export_api import SlackAPIError
from test_export import FixtureAPI, ROOT, REPLY

MEMBERS = ["UFOURTH1", "UMEMBER1", "UOWNER01", "UTHIRD01"]


class SelectedAPI(FixtureAPI):
    def __init__(self):
        super().__init__()
        self.root["subtype"] = "document_comment_root"
        self.root["document_comment"] = {"thread_id": "section-example"}
        self.raws = {
            "CFILE01": {"id": "CFILE01", "name": "file-comments", "is_private": True,
                        "is_file": True, "is_thread_only": True, "is_member": True},
            "CFILE02": {"id": "CFILE02", "name": "other-comments", "is_private": True},
            "DSELF001": {"id": "DSELF001", "is_im": True, "user": self.owner},
        }
        self.unavailable_members = False
        self.inaccessible_info = False
        self.return_wrong_id = False

    def call(self, method, **params):
        if method == "conversations.info":
            self.calls.append((method, params))
            if self.inaccessible_info:
                raise SlackAPIError(method, "channel_not_found")
            return {"ok": True, "channel": {"id": "CWRONG01"} if self.return_wrong_id
                    else dict(self.raws[params["channel"]])}
        if method == "conversations.members":
            self.calls.append((method, params))
            if self.unavailable_members:
                raise SlackAPIError(method, "not_in_channel")
            if params.get("cursor"):
                return {"ok": True, "members": MEMBERS[2:]}
            return {"ok": True, "members": MEMBERS[:2],
                    "response_metadata": {"next_cursor": "member-page-2"}}
        if method == "users.list":
            self.calls.append((method, params))
            return {"ok": True, "members": [
                {"id": uid, "name": uid.lower(), "profile": {"email": uid.lower() + "@example.invalid"}}
                for uid in MEMBERS]}
        return super().call(method, **params)


class SelectedExportTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.output = Path(self.temporary.name) / "selected.zip"
        self.api = SelectedAPI()

    def run_export(self, channels, *, scope="all"):
        with patch.object(exporter, "Slack", return_value=self.api):
            return exporter.export("TEXAMPLE1", scope, self.output,
                                   token="xoxp-synthetic", channels=channels)

    def read(self, name):
        with zipfile.ZipFile(self.output) as archive:
            return json.loads(archive.read("slack-archive/" + name))

    def checkpoint_binding(self):
        path = Path(str(self.output) + ".work") / "export.sqlite3"
        with closing(sqlite3.connect(path)) as database:
            return json.loads(database.execute("SELECT value FROM meta WHERE key='binding'").fetchone()[0])

    def method_calls(self, method):
        return [params for called, params in self.api.calls if called == method]

    def test_selected_file_conversation_keeps_private_acl_and_source_thread(self):
        report = self.run_export(["CFILE01"])
        self.assertEqual(report["messages"], 2)
        self.assertEqual(self.read("manifest.json")["selected_channels"], ["CFILE01"])
        conversation, = self.read("conversations.json")
        self.assertEqual(conversation["type"], "Private Channel")
        self.assertEqual(conversation["source_kind"], "file_conversation")
        self.assertEqual(conversation["members"], MEMBERS)
        self.assertTrue(conversation["slack_raw"]["is_thread_only"])
        with zipfile.ZipFile(self.output) as archive:
            messages = [json.loads(line) for line in archive.read("slack-archive/messages.jsonl").splitlines()]
        self.assertEqual([(m["channel_id"], m["ts"]) for m in messages],
                         [("CFILE01", ROOT), ("CFILE01", REPLY)])
        self.assertEqual(messages[0]["slack_raw"]["subtype"], "document_comment_root")
        self.assertEqual(messages[1]["thread_ts"], ROOT)
        self.assertEqual(self.method_calls("conversations.list"), [])
        self.assertEqual(len(self.method_calls("conversations.members")), 2)

    def test_dm_selection_remains_personal_and_self_dm_has_one_member(self):
        self.run_export(["DSELF001"], scope="dm")
        conversation, = self.read("conversations.json")
        self.assertEqual(conversation["type"], "Direct Message")
        self.assertEqual(conversation["members"], ["UOWNER01"])
        self.assertEqual(self.method_calls("conversations.members"), [])

    def test_private_channel_conflicts_with_personal_scope_before_history(self):
        with self.assertRaisesRegex(ValueError, "non-DM|scope"):
            self.run_export(["CFILE01"], scope="dm")
        self.assertFalse(self.output.exists())
        self.assertEqual(self.method_calls("conversations.history"), [])

    def test_canonical_selection_resumes_without_resetting_members_or_inventory(self):
        self.api.fail_next_history = True
        with self.assertRaisesRegex(RuntimeError, "interruption"):
            self.run_export(["CFILE02", "CFILE01", "CFILE02"])
        self.assertEqual(self.checkpoint_binding()["channels"], ["CFILE01", "CFILE02"])
        self.run_export(["CFILE01", "CFILE02"])
        self.assertEqual(len(self.method_calls("conversations.info")), 2)
        self.assertEqual(self.read("manifest.json")["selected_channels"], ["CFILE01", "CFILE02"])
        self.assertTrue(all(item["members"] == MEMBERS for item in self.read("conversations.json")))

    def test_changed_selected_ids_cannot_reuse_checkpoint(self):
        self.api.fail_next_history = True
        with self.assertRaises(RuntimeError):
            self.run_export(["CFILE01"])
        with self.assertRaisesRegex(ValueError, "mismatch"):
            self.run_export(["CFILE02"])
        self.assertEqual(len(self.method_calls("conversations.info")), 1)
        self.assertFalse(self.output.exists())

    def test_default_inventory_preserves_original_checkpoint_binding(self):
        self.api.fail_next_history = True
        with patch.object(exporter, "Slack", return_value=self.api):
            with self.assertRaises(RuntimeError):
                exporter.export("TEXAMPLE1", "all", self.output, token="xoxp-synthetic")
            self.assertEqual(set(self.checkpoint_binding()),
                             {"workspace", "owner", "origin", "scope", "output"})
            exporter.export("TEXAMPLE1", "all", self.output, token="xoxp-synthetic")
        self.assertNotIn("selected_channels", self.read("manifest.json"))
        self.assertEqual(self.method_calls("conversations.info"), [])

    def test_invalid_selection_is_rejected_before_authorization(self):
        for selected in [[], "CFILE01", ["cfile01"], [" CFILE01"], [3], ["CFILE01/other"]]:
            with self.subTest(selected=selected), patch.object(exporter, "Slack") as transport:
                with self.assertRaises(ValueError):
                    exporter.export("TEXAMPLE1", "all", self.output,
                                    token="xoxp-synthetic", channels=selected)
                transport.assert_not_called()

    def test_inaccessible_explicit_id_is_not_replaced_with_workspace_inventory(self):
        self.api.inaccessible_info = True
        with self.assertRaises(SlackAPIError):
            self.run_export(["CFILE01"])
        self.assertFalse(self.output.exists())
        self.assertEqual(self.method_calls("conversations.list"), [])

    def test_mismatched_info_is_rejected_before_history(self):
        self.api.return_wrong_id = True
        with self.assertRaisesRegex(RuntimeError, "selected|mismatch"):
            self.run_export(["CFILE01"])
        self.assertEqual(self.method_calls("conversations.history"), [])

    def test_unavailable_acl_is_explicit_and_never_inferred_from_authors(self):
        self.api.unavailable_members = True
        self.run_export(["CFILE01"])
        conversation, = self.read("conversations.json")
        self.assertEqual(conversation["membership_status"], "unavailable")
        self.assertEqual(conversation["members"], [])
        self.assertIn("members_unavailable", self.read("manifest.json")["exceptions_by_kind"])

    def test_repeated_cli_channel_flags_reach_exporter(self):
        ns = cli.parser().parse_args(["export", "--scope", "all",
                                      "--channel", "CFILE02", "--channel", "CFILE01"])
        log = SimpleNamespace(progress=lambda _event: None)
        with patch.object(cli_actions.auth, "ensure", return_value={"workspace_id": "TEXAMPLE1"}), \
                patch.object(exporter, "export", return_value={}) as export_call, \
                patch.object(cli_actions, "output"):
            cli_actions.export_command(ns, log)
        self.assertEqual(export_call.call_args.kwargs["channels"], ["CFILE02", "CFILE01"])


if __name__ == "__main__":
    unittest.main()
