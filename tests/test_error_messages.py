"""People see a next step for every error code, and only identifying details."""
import contextlib
import http.client
import io
import json
import sqlite3
import subprocess
import unittest
from unittest.mock import Mock, patch

import test_importer
from slack_cli import cli_actions
from slack_cli.cli import main
from slack_cli.import_bundle import write_bundle
from slack_cli.import_identity import resolve_identities
from slack_cli.archive_input import Archive
from slack_cli.migration_common import MigrationError
from slack_cli.migration_messages import FRIENDLY, GENERIC
from slack_cli.wizard_jobs import safe_error_details

COMMON = (
    "import_plan_changed", "attachment_unavailable", "native_import_failed",
    "identity_username_collision", "ambiguous_identity", "upload_checkpoint_mismatch",
    "reaction_actor_count_mismatch", "channel_name_collision", "mmctl_command_failed",
    "message_exceeds_native_limit", "native_timestamp_identity_collision", "private_channel_additions_unconfirmed",
    "channel_adoption_unconfirmed", "unbound_destination_channel",
)
# Assembled so that this synthetic value is not mistaken for a real credential.
FAKE_TOKEN = "xox" + "p-111-222-333-synthetic"


class FriendlyErrorTests(unittest.TestCase):
    def test_the_commonly_hit_codes_have_specific_text_with_their_code_first(self):
        for code in COMMON:
            with self.subTest(code=code):
                message = str(MigrationError(code))
                self.assertTrue(message.startswith(code + ": "))
                self.assertIn(code, FRIENDLY)
                self.assertNotIn(GENERIC, message)

    def test_the_channels_a_stop_names_are_among_the_details_people_see(self):
        rows = [{"channel_id": "a" * 26, "name": "launch", "reason": "archived, no recorded creator, holds no post of this archive"}]
        error = MigrationError("channel_adoption_unconfirmed", channel_ids=["a" * 26], count=1, unvouched_channels=rows)
        self.assertEqual(safe_error_details(error)["unvouched_channels"], rows)

    def test_any_other_code_still_ends_with_a_next_step(self):
        message = str(MigrationError("some_future_code"))
        self.assertEqual(message, "some_future_code: " + GENERIC)
        self.assertIn("run the preview again", GENERIC)

    def test_every_listed_text_is_a_sentence_for_people(self):
        for code, text in FRIENDLY.items():
            with self.subTest(code=code):
                self.assertTrue(text[0].isupper() and text.endswith("."))
                # The text explains the code; it does not repeat another code at the reader.
                self.assertFalse([other for other in FRIENDLY if other in text])


class OutsideFailureTests(unittest.TestCase):
    """Failures of helper programs, the saved progress and the network end in a sentence."""

    def run_failing(self, error):
        shown = io.StringIO()
        with patch.dict(cli_actions.HANDLERS, {"inspect": Mock(side_effect=error)}), \
             contextlib.redirect_stderr(shown):
            return main(["inspect", "archive.zip"]), shown.getvalue()

    def test_each_family_gets_a_next_step_and_no_traceback(self):
        cases = (
            (subprocess.TimeoutExpired(["/run/current-system/sw/bin/systemctl", "stop", "chatapp.service"], 360),
             "systemctl did not finish within 360 seconds"),
            (subprocess.CalledProcessError(3, ["/usr/bin/zfs", "list", "pool/data"]),
             "zfs failed with exit status 3"),
            (sqlite3.DatabaseError("file is not a database"),
             "the saved export progress could not be read (DatabaseError)"),
            (http.client.IncompleteRead(b"par"), "the connection ended before a whole answer arrived"),
        )
        for error, expected in cases:
            with self.subTest(error=type(error).__name__):
                code, shown = self.run_failing(error)
                self.assertEqual(code, 1)
                self.assertIn("slack-cli: " + expected, shown)
                self.assertNotIn("Traceback", shown)
                self.assertNotIn("pool/data", shown)  # the command's arguments are not echoed

    def test_a_program_name_is_all_that_is_kept_of_the_command(self):
        code, shown = self.run_failing(subprocess.CalledProcessError(1, "/usr/bin/zfs list secret-pool"))
        self.assertIn("zfs failed with exit status 1", shown)
        self.assertNotIn("secret-pool", shown)


class SafeDetailTests(unittest.TestCase):
    def details(self, **values):
        return safe_error_details(MigrationError("channel_name_collision", **values))

    def test_identifying_details_survive_and_content_never_does(self):
        shown = self.details(destination_name="general", channel_ids=["C1", "C2"], file_id="F1",
                             ts="1700000000.000001", report="/home/user/state/reports",
                             text="private message body", message="another body",
                             access_token=FAKE_TOKEN, token="secret")
        self.assertEqual(shown, {"destination_name": "general", "channel_ids": ["C1", "C2"],
                                 "file_id": "F1", "ts": "1700000000.000001",
                                 "report": "/home/user/state/reports"})

    def test_values_that_look_like_credentials_are_redacted(self):
        shown = self.details(reason="Bearer abc.def-ghi and " + FAKE_TOKEN)
        self.assertNotIn("abc.def", json.dumps(shown))
        self.assertNotIn(FAKE_TOKEN, json.dumps(shown))

    def test_long_lists_are_bounded(self):
        shown = self.details(channel_ids=["C%03d" % index for index in range(500)])
        self.assertEqual(len(shown["channel_ids"]), 20)

    def test_sets_become_stable_lists(self):
        shown = self.details(fields={"locale", "roles"})
        self.assertEqual(shown["fields"], ["locale", "roles"])


class FriendlyCommandLineTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_importer.ImportTests("test_inspection_is_self_contained")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)

    def test_a_damaged_archive_prints_its_code_and_what_to_do(self):
        self.fixture.manifest["message_count"] = 9
        self.fixture.write()
        errors = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(errors):
            self.assertEqual(main(["inspect", str(self.fixture.source)]), 1)
        self.assertIn("slack-cli: archive_message_count_mismatch: ", errors.getvalue())
        self.assertIn("Export it again.", errors.getvalue())

    def test_a_native_collision_names_the_conversation_and_time(self):
        f = self.fixture
        f.messages[1].update(ts="1700000000.000002", text="hello", thread_ts=None, is_thread_reply=False)
        f.write()
        with Archive(f.source) as source:
            with self.assertRaises(MigrationError) as caught:
                write_bundle(source, f.root / "native.zip", resolve_identities(source, f.targets()))
        self.assertEqual(safe_error_details(caught.exception),
                         {"channel_id": "DONE", "ts": "1700000000.000002"})


if __name__ == "__main__":
    unittest.main()
