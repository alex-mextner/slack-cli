"""Behavioral tests of native import planning and archive boundaries."""

import hashlib
import json
from pathlib import Path
import tempfile
import unittest
import zipfile

from slack_cli.archive_input import Archive, inspect_archive
from slack_cli.import_bundle import write_bundle
from slack_cli.import_identity import resolve_identities
from slack_cli.mmctl import validation_summary


class ImportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / "archive.zip"
        self.manifest = {
            "format": "slack-connector-text-archive",
            "format_version": 2,
            "workspace": {"id": "TTEST01"},
            "self": {"id": "UONE"},
            "message_count": 2,
            "export_state": "complete",
            "binary_attachments_downloaded": True,
        }
        self.conversations = [
            {
                "id": "DONE",
                "type": "Direct Message",
                "user_id": "UTWO",
                "members": ["UONE", "UTWO"],
            }
        ]
        self.users = [
            {"id": "UONE", "email": "one@example.test", "kind": "human"},
            {"id": "UTWO", "email": "two@example.test", "kind": "human"},
        ]
        self.messages = [
            {
                "channel_id": "DONE",
                "ts": "1700000000.000001",
                "user_id": "UONE",
                "text": "hello",
                "files": [],
                "reactions": [],
            },
            {
                "channel_id": "DONE",
                "ts": "1700000001.000001",
                "user_id": "UTWO",
                "text": "reply",
                "thread_ts": "1700000000.000001",
                "is_thread_reply": True,
                "files": [],
                "reactions": [],
            },
        ]
        self.files = []
        self.binary = {}
        self.write()

    def tearDown(self):
        self.temp.cleanup()

    def write(self):
        with zipfile.ZipFile(self.source, "w") as z:
            for name, obj in [
                ("manifest.json", self.manifest),
                ("users.json", self.users),
                ("conversations.json", self.conversations),
                ("attachments.json", {"schema_version": 1, "files": self.files}),
            ]:
                z.writestr("slack-archive/" + name, json.dumps(obj))
            z.writestr(
                "slack-archive/messages.jsonl",
                "".join(json.dumps(x) + "\n" for x in self.messages),
            )
            for name, content in self.binary.items():
                z.writestr(name, content)

    def targets(self):
        return [
            {"id": "m1", "username": "one", "email": "one@example.test"},
            {"id": "m2", "username": "two", "email": "two@example.test"},
        ]

    def test_inspection_is_self_contained(self):
        result = inspect_archive(self.source)
        self.assertEqual(result["messages"], 2)
        self.assertEqual(result["replies"], 1)

    def test_native_files_and_replies(self):
        content = b"attachment body\n"
        path = "slack-archive/files/FONE/note.txt"
        self.files = [
            {
                "file_id": "FONE",
                "name": "note.txt",
                "available": True,
                "bytes": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
                "path": path,
            }
        ]
        self.binary = {path: content}
        self.messages[0]["files"] = [{"id": "FONE", "name": "note.txt"}]
        self.write()
        with Archive(self.source) as archive:
            users = resolve_identities(archive, self.targets())
            result = write_bundle(
                archive, self.root / "native.zip", users, team="glide-vc"
            )
        with zipfile.ZipFile(result["path"]) as z:
            rows = [json.loads(x) for x in z.read("import.jsonl").splitlines()]
            post = next(x["direct_post"] for x in rows if x["type"] == "direct_post")
            self.assertEqual(post["channel_members"], ["one", "two"])
            self.assertEqual(post["replies"][0]["user"], "two")
            self.assertEqual(z.read("data/" + post["attachments"][0]["path"]), content)
            self.assertEqual(
                post["props"]["chatapp_slack_import"]["source_ts"], "1700000000.000001"
            )

    def test_attachment_digest_mismatch_fails(self):
        path = "slack-archive/files/FONE/note.txt"
        self.binary = {path: b"bad"}
        self.files = [
            {
                "file_id": "FONE",
                "name": "note.txt",
                "available": True,
                "bytes": 3,
                "sha256": "0" * 64,
                "path": path,
            }
        ]
        self.messages[0]["files"] = [{"id": "FONE", "name": "note.txt"}]
        self.write()
        with Archive(self.source) as archive:
            with self.assertRaisesRegex(ValueError, "attachment_digest"):
                write_bundle(
                    archive,
                    self.root / "native.zip",
                    resolve_identities(archive, self.targets()),
                    team="glide-vc",
                )
        self.assertFalse((self.root / "native.zip").exists())

    def test_duplicate_key_and_orphan_thread_fail(self):
        self.messages.append(self.messages[0])
        self.write()
        with self.assertRaisesRegex(ValueError, "duplicate_source_key"):
            inspect_archive(self.source)
        self.messages.pop()
        self.messages[1]["thread_ts"] = "1700000999.000001"
        self.write()
        with self.assertRaisesRegex(ValueError, "orphan_thread"):
            inspect_archive(self.source)

    def test_ambiguous_email_requires_mapping(self):
        with Archive(self.source) as archive:
            targets = self.targets() + [
                {"id": "m3", "username": "other", "email": "ONE@example.test"}
            ]
            with self.assertRaisesRegex(ValueError, "ambiguous_identity"):
                resolve_identities(archive, targets)

    def test_unresolved_humans_and_bots_are_disabled(self):
        self.users.append({"id": "BONE", "kind": "bot"})
        self.messages[0]["reactions"] = [
            {"name": "thumbsup", "count": 1, "users": ["BONE"]}
        ]
        self.write()
        with Archive(self.source) as archive:
            users = resolve_identities(archive, [])
            self.assertTrue(
                all(row["new"] and row["disabled"] for row in users.values())
            )

    def test_private_archive_path_is_not_extracted(self):
        with zipfile.ZipFile(self.source, "a") as z:
            z.writestr("../escape", b"x")
        with self.assertRaisesRegex(ValueError, "unsafe_archive_path"):
            inspect_archive(self.source)

    def test_mmctl_validation_requires_final_summary(self):
        good = (
            '["checking"]\n[{"file_name":"native.zip","total_lines":3,"errors":null}]'
        )
        self.assertEqual(validation_summary(good)["total_lines"], 3)
        with self.assertRaisesRegex(ValueError, "validation_failed"):
            validation_summary(
                '[{"file_name":"native.zip","total_lines":3,"errors":[{"line_number":2}]}]'
            )
        with self.assertRaisesRegex(ValueError, "validation_summary_missing"):
            validation_summary('["done"]')


if __name__ == "__main__":
    unittest.main()
