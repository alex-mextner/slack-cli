"""Recognize only proven existing-user reference errors from pinned mmctl 12.1.1."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from slack_cli import mmctl
from slack_cli.migration_common import MigrationError
from slack_cli.mmctl_compat import verify_existing_references


class ExistingUsers:
    origin = "https://migration.invalid"
    token = "synthetic-token"
    native_socket = None

    def __init__(self):
        self.calls = []
        self.values = {
            "a" * 26: {"id": "a" * 26, "username": "owner", "email": "owner@example.test", "delete_at": 0},
            "b" * 26: {"id": "b" * 26, "username": "member", "email": "member@example.test", "delete_at": 0},
        }

    def request(self, method, path):
        self.calls.append((method, path))
        if method != "GET":
            raise AssertionError("Compatibility verification must be read-only")
        if path == "/config/client?format=old":
            return {"Version": "12.1.1"}
        value = self.values.get(path.removeprefix("/users/"))
        if value is None:
            raise MigrationError("mattermost_http_error", status=404)
        return copy.deepcopy(value)


class NativeUserCompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "mattermost-import.zip"
        self.binary = Path(self.temporary.name) / "mmctl"
        self.binary.write_bytes(b"synthetic executable identity")
        self.client = ExistingUsers()
        self.users = {
            "UOWNER": {"id": "a" * 26, "username": "owner", "email": "owner@example.test", "new": False, "disabled": False},
            "UMEMBER": {"id": "b" * 26, "username": "member", "email": "member@example.test", "new": False, "disabled": False},
            "UHISTORY": {"id": None, "username": "history", "email": "history@example.test", "new": True, "disabled": True},
        }
        self.rows = [
            {"type": "version", "version": 1},
            {"type": "user", "user": {"username": "history", "email": "history@example.test", "delete_at": 1}},
            {"type": "direct_channel", "direct_channel": {"members": ["member", "owner", "history"]}},
            {"type": "post", "post": {"user": "owner", "message": "source", "create_at": 1,
             "replies": [{"user": "member", "message": "reply", "create_at": 2,
                          "reactions": [{"user": "history", "emoji_name": "heart", "create_at": 2}]}]}},
            {"type": "direct_post", "direct_post": {"user": "member", "channel_members": ["member", "owner"],
             "message": "direct", "create_at": 3}},
        ]
        self.summary = {"file_name": str(self.path), "total_lines": len(self.rows), "errors": [
            self.error(3, "direct_channel.members[0]", "member"),
            self.error(4, "post.user", "owner"),
            self.error(5, "direct_post.user", "member"),
            self.error(5, "direct_post.channel_members[0]", "member"),
        ]}
        self.write()

    def error(self, line, field, username):
        return {"archive_name": self.path.name, "file_name": "import.jsonl", "current_line": line,
                "total_lines": len(self.rows), "field_name": field,
                "error": 'reference to unknown user "' + username + '"'}

    def write(self):
        with zipfile.ZipFile(self.path, "w") as archive:
            archive.writestr("import.jsonl", "".join(json.dumps(row) + "\n" for row in self.rows))

    def verify(self, **overrides):
        arguments = {"server_version": "12.1.1", "binary": self.binary}
        arguments.update(overrides)
        fingerprint = mmctl.BUILDS["12.1.1"]["linux_amd64"][2]
        with patch("slack_cli.mmctl_compat.digest_file", return_value=fingerprint):
            return verify_existing_references(self.summary, self.path, self.client, self.users, **arguments)

    def assert_rejected(self, **overrides):
        with self.assertRaisesRegex(MigrationError, "validation_failed"):
            self.verify(**overrides)

    def test_exact_errors_are_proven_without_changing_archive_or_summary(self):
        before, summary = self.path.read_bytes(), copy.deepcopy(self.summary)
        result = self.verify()
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.summary, summary)
        self.assertEqual(result["matched_errors"], 4)
        self.assertEqual(result["affected_lines"], 3)
        self.assertEqual({row["username"] for row in result["verified_existing_users"]}, {"owner", "member"})
        self.assertEqual(result["validated_new_references"], ["history"])
        self.assertEqual(len([path for _, path in self.client.calls if path.startswith("/users/")]), 2)

    def test_native_report_keeps_complete_original_errors_and_separate_assessment(self):
        reports = Path(self.temporary.name) / "reports"
        native = mmctl.Mmctl(self.binary, self.client.origin, self.client.token,
                             reports=reports, validation_client=self.client,
                             identities=self.users, server_version="12.1.1")
        fingerprint = mmctl.BUILDS["12.1.1"]["linux_amd64"][2]
        with patch.object(native, "run", return_value=json.dumps(self.summary)), \
             patch("slack_cli.mmctl_compat.digest_file", return_value=fingerprint):
            result = native.validate(self.path)
        evidence = json.loads(Path(result["report"]).read_text())
        self.assertEqual(evidence["native_summary"], self.summary)
        self.assertEqual(result["native_errors"], 4)
        self.assertEqual(result["unresolved_errors"], 0)
        self.assertEqual(result["status"], "verified_existing_references")
        self.assertEqual(native.validation_receipt, result)

    def test_live_target_version_change_is_rejected(self):
        original = self.client.request
        def request(method, path):
            return {"Version": "12.2.0"} if path.startswith("/config/") else original(method, path)
        self.client.request = request
        self.assert_rejected()

    def test_unknown_username_and_new_user_error_are_not_compatible(self):
        for username in ("stranger", "history"):
            with self.subTest(username=username):
                self.summary["errors"] = [self.error(4, "post.user", username)]
                self.rows[3]["post"]["user"] = username
                self.write()
                self.assert_rejected()

    def test_renamed_removed_or_newly_disabled_existing_user_fails(self):
        original = copy.deepcopy(self.client.values)
        for change in ("renamed", "removed", "disabled", "wrong_id", "email"):
            with self.subTest(change=change):
                self.client.values = copy.deepcopy(original)
                target = self.client.values["b" * 26]
                if change == "removed":
                    del self.client.values["b" * 26]
                else:
                    key, value = {"renamed": ("username", "new-name"), "disabled": ("delete_at", 1),
                                  "wrong_id": ("id", "c" * 26), "email": ("email", "other@example.test")}[change]
                    target[key] = value
                self.assert_rejected()

    def test_planned_disabled_historical_user_remains_disabled(self):
        self.users["UMEMBER"]["disabled"] = True
        self.client.values["b" * 26]["delete_at"] = 123
        result = self.verify()
        self.assertTrue(next(row for row in result["verified_existing_users"] if row["username"] == "member")["disabled"])

    def test_extra_non_user_validation_error_stops_entire_assessment(self):
        self.summary["errors"].append({**self.error(4, "post.attachments[0]", "owner"), "error": "missing attachment file"})
        self.assert_rejected()
        self.assertEqual(self.client.calls, [])

    def test_wrong_version_or_unpinned_binary_cannot_use_compatibility(self):
        for version in ("12.1.0", "12.1.1-custom", "12.2.0", ""):
            with self.subTest(version=version):
                self.assert_rejected(server_version=version)
        with self.assertRaisesRegex(MigrationError, "validation_failed"):
            verify_existing_references(self.summary, self.path, self.client, self.users,
                                       server_version="12.1.1", binary=self.binary)
        self.assertEqual(self.client.calls, [])

    def test_unreported_member_reply_and_reaction_references_are_checked(self):
        original = copy.deepcopy(self.rows)
        for location in ("member", "reply", "reaction"):
            with self.subTest(location=location):
                self.rows = copy.deepcopy(original)
                if location == "member":
                    self.rows[2]["direct_channel"]["members"][1] = "stranger"
                elif location == "reply":
                    self.rows[3]["post"]["replies"][0]["user"] = "stranger"
                else:
                    self.rows[3]["post"]["replies"][0]["reactions"][0]["user"] = "stranger"
                self.write()
                self.assert_rejected()

    def test_wrong_line_field_shape_and_archive_are_rejected(self):
        original = copy.deepcopy(self.summary)
        cases = [("current_line", True), ("current_line", 99), ("total_lines", 99),
                 ("file_name", "other.jsonl"), ("archive_name", "other.zip"),
                 ("field_name", "direct_channel.members[99]"), ("error", 'reference to unknown user "owner"')]
        for key, value in cases:
            with self.subTest(key=key, value=value):
                self.summary = copy.deepcopy(original)
                self.summary["errors"][0][key] = value
                self.assert_rejected()
        self.summary = copy.deepcopy(original)
        self.summary["errors"][0]["unexpected"] = "extra"
        self.assert_rejected()

    def test_existing_user_definition_or_missing_new_definition_fails(self):
        self.rows[1]["user"] = {"username": "owner", "email": "owner@example.test"}
        self.write()
        self.assert_rejected()


if __name__ == "__main__":
    unittest.main()
