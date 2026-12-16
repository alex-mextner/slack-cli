"""Explicitly incomplete archives can be inspected without weakening native import."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from slack_cli.archive_input import Archive, inspect_archive
from slack_cli import importer
from slack_cli.migration_common import MigrationError

ROOT = "1700000000.000001"


def message(ts="1700000001.000001", parent=ROOT):
    return {"channel_id": "CEXAMPLE1", "ts": ts, "thread_ts": parent,
            "is_thread_reply": bool(parent), "user_id": "UOWNER01", "text": "Synthetic reply",
            "files": [], "reactions": []}


class ReadOnlyClient:
    origin = "https://target.invalid"

    def __init__(self):
        self.requests = []

    def me(self):
        self.requests.append(("GET", "/users/me"))
        return {"id": "u"*26, "roles": "system_admin", "delete_at": 0}

    def request(self, method, path, *_args, **_kwargs):
        self.requests.append((method, path))
        raise AssertionError("No target API call should follow orphan preflight")


class PartialArchiveInspectionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.path = self.base / "source.zip"

    def write(self, rows=None, *, state="complete_with_exceptions", version=2, messages=True):
        rows = rows if rows is not None else [message()]
        manifest = {"format": "slack-connector-text-archive", "format_version": version,
                    "workspace": {"id": "TEXAMPLE1"}, "self": {"id": "UOWNER01"},
                    "message_count": len(rows), "export_state": state,
                    "exceptions_by_kind": {"thread_incomplete": 1}}
        with zipfile.ZipFile(self.path, "w") as archive:
            archive.writestr("slack-archive/manifest.json", json.dumps(manifest))
            archive.writestr("slack-archive/conversations.json", json.dumps([
                {"id": "CEXAMPLE1", "type": "Public Channel", "name": "synthetic",
                 "members": ["UOWNER01"]}]))
            archive.writestr("slack-archive/users.json", json.dumps([{"id": "UOWNER01"}]))
            if messages:
                archive.writestr("slack-archive/messages.jsonl",
                                 "".join(json.dumps(row) + "\n" for row in rows))
        return self.path

    def test_inspection_preserves_orphan_rows_and_exposes_exact_diagnostics(self):
        self.write([message(), message("1700000002.000001")])
        result = inspect_archive(self.path)
        self.assertEqual(result["messages"], 2)
        self.assertEqual(result["replies"], 2)
        self.assertFalse(result["importable"])
        self.assertEqual(result["orphan_thread_count"], 1)
        self.assertEqual(result["orphan_reply_count"], 2)
        self.assertEqual(result["thread_diagnostics_truncated"], 0)
        self.assertEqual(result["thread_diagnostics"][0], {
            "code": "orphan_thread", "channel_id": "CEXAMPLE1",
            "ts": "1700000001.000001", "thread_ts": ROOT})
        with Archive(self.path, allow_incomplete_threads=True) as source:
            self.assertEqual(len(source.messages), 2)
            self.assertNotIn(("CEXAMPLE1", ROOT), source.messages)

    def test_inspection_diagnostics_are_bounded_with_exact_counts(self):
        self.write([message(f"{1700000001 + index}.000001") for index in range(103)])
        result = inspect_archive(self.path)
        self.assertEqual(result["orphan_reply_count"], 103)
        self.assertEqual(result["orphan_thread_count"], 1)
        self.assertEqual(len(result["thread_diagnostics"]), 100)
        self.assertEqual(result["thread_diagnostics_truncated"], 3)

    def test_default_archive_reader_remains_strict(self):
        self.write()
        with self.assertRaises(MigrationError) as raised:
            Archive(self.path)
        self.assertEqual(raised.exception.code, "orphan_thread")

    def test_complete_archive_cannot_hide_missing_root_as_partial(self):
        self.write(state="complete")
        with self.assertRaises(MigrationError) as raised:
            inspect_archive(self.path)
        self.assertEqual(raised.exception.code, "orphan_thread")

    def test_legacy_v1_archive_cannot_opt_into_partial_thread_semantics(self):
        self.write(version=1)
        with self.assertRaises(MigrationError) as raised:
            inspect_archive(self.path)
        self.assertEqual(raised.exception.code, "orphan_thread")

    def test_native_import_rejects_before_session_or_any_target_mutation(self):
        self.write()
        client = ReadOnlyClient()
        with patch.object(importer, "Mattermost", return_value=client), \
                patch.object(importer, "ImportSession") as session, \
                patch.object(importer, "_execute") as execute:
            with self.assertRaises(MigrationError) as raised:
                importer.import_archive(self.path, client.origin, access_token="synthetic",
                                        state_dir=self.base / "state",
                                        allow_missing_attachments=True)
        self.assertEqual(raised.exception.code, "orphan_thread")
        session.assert_not_called()
        execute.assert_not_called()
        self.assertEqual(client.requests, [("GET", "/users/me")])

    def test_missing_messages_member_has_structured_error(self):
        self.write([], messages=False)
        with self.assertRaises(MigrationError) as raised:
            inspect_archive(self.path)
        self.assertEqual(raised.exception.code, "archive_member_missing")
        self.assertEqual(raised.exception.details["member"], "slack-archive/messages.jsonl")

    def test_partial_marker_does_not_allow_invalid_parent_timestamp(self):
        self.write([message(parent="not-a-timestamp")])
        with self.assertRaises(MigrationError) as raised:
            inspect_archive(self.path)
        self.assertEqual(raised.exception.code, "invalid_slack_timestamp")

    def test_partial_marker_does_not_allow_reply_before_missing_root(self):
        self.write([message(ts="1699999999.000001")])
        with self.assertRaises(MigrationError) as raised:
            inspect_archive(self.path)
        self.assertEqual(raised.exception.code, "reply_precedes_root")

    def test_partial_marker_does_not_allow_nested_threads(self):
        self.write([message(ROOT, None), message(),
                    message("1700000002.000001", "1700000001.000001")])
        with self.assertRaises(MigrationError) as raised:
            inspect_archive(self.path)
        self.assertEqual(raised.exception.code, "nested_thread")

    def test_complete_topology_is_still_inspectable(self):
        self.write([message(ROOT, None), message()], state="complete")
        result = inspect_archive(self.path)
        self.assertEqual(result["messages"], 2)
        self.assertEqual(result["orphan_reply_count"], 0)
        self.assertEqual(result["thread_diagnostics"], [])
        self.assertNotIn("importable", result)


if __name__ == "__main__":
    unittest.main()
