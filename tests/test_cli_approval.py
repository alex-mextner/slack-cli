"""Nothing is imported unless the command carries the digest of a preview that was reviewed."""
import contextlib
import io
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from slack_cli import cli, cli_actions
from slack_cli.migration_common import MigrationError

DIGEST = "a" * 64
CREDENTIAL = {"access_token": "synthetic"}
PREVIEW = {"status": "preview", "plan_digest": DIGEST, "messages": 3}


class Log:
    def __init__(self):
        self.events = []
        self.progress = None

    def event(self, stage, **values):
        self.events.append(stage)


class ImportCommand(unittest.TestCase):
    def run_import(self, *arguments, preview=PREVIEW):
        ns = cli.parser().parse_args(["import", "slack.zip", *arguments])
        log, errors, shown = Log(), io.StringIO(), []
        with patch.object(cli_actions.auth, "ensure", return_value=CREDENTIAL), \
             patch.object(cli_actions, "output", shown.append), \
             patch("slack_cli.importer.import_archive", return_value=preview) as run, \
             contextlib.redirect_stderr(errors):
            code = cli_actions.import_command(ns, log)
        return SimpleNamespace(code=code, calls=run.call_args_list, log=log, errors=errors.getvalue(),
                               shown=shown)

    def test_a_dry_run_only_previews(self):
        result = self.run_import("--dry-run")
        self.assertEqual((result.code, result.shown), (0, [PREVIEW]))
        self.assertEqual([call.kwargs["execute"] for call in result.calls], [False])

    def test_without_a_digest_the_preview_is_printed_and_nothing_is_imported(self):
        result = self.run_import()
        self.assertEqual(result.code, 2)
        self.assertEqual([call.kwargs["execute"] for call in result.calls], [False])
        self.assertEqual(result.shown, [PREVIEW])
        self.assertIn("--plan-digest " + DIGEST, result.errors)
        self.assertEqual(result.log.events, [])

    def test_the_hint_names_the_flags_the_reviewed_plan_needs(self):
        preview = {**PREVIEW, "unconfirmed_identity_matches": [{"slack_id": "U1"}, {"slack_id": "U2"}],
                   "private_channel_additions": [{"usernames": ["a", "b"]}, {"usernames": ["c"]}], "missing_attachments": 4}
        errors = self.run_import(preview=preview).errors
        self.assertIn("--plan-digest " + DIGEST + " --confirm-identity-matches (after checking the 2 matches listed above)"
                      " --confirm-private-channel-additions (after checking the 3 additions listed above)"
                      " --allow-missing-attachments (4 files unavailable)", errors)
        single = {**PREVIEW, "unconfirmed_identity_matches": [{"slack_id": "U1"}], "missing_attachments": 1}
        self.assertIn("(after checking the 1 match listed above) --allow-missing-attachments (1 file unavailable)",
                      self.run_import(preview=single).errors)

    def test_the_hint_leaves_out_what_the_plan_does_not_need_or_the_command_already_carries(self):
        self.assertNotIn("--confirm", self.run_import().errors)
        self.assertNotIn("--allow-missing", self.run_import().errors)
        needy = {**PREVIEW, "unconfirmed_identity_matches": [{"slack_id": "U1"}], "missing_attachments": 1}
        carried = self.run_import("--confirm-identity-matches", "--allow-missing-attachments", preview=needy).errors
        self.assertNotIn("--confirm-identity-matches (", carried)
        self.assertNotIn("--allow-missing-attachments (", carried)

    def test_a_regular_users_preview_still_hands_off_to_the_operator(self):
        result = self.run_import(preview={"status": "requires_operator", "requires_operator": True})
        self.assertEqual(result.code, 2)
        self.assertNotIn("--plan-digest", result.errors)

    def test_the_reviewed_digest_is_the_only_thing_executed_and_is_recorded_as_such(self):
        result = self.run_import("--plan-digest", DIGEST, "--confirm-identity-matches", preview={"status": "complete"})
        self.assertEqual(result.code, 0)
        self.assertEqual(len(result.calls), 1)
        options = result.calls[0].kwargs
        self.assertEqual((options["execute"], options["expected_plan_digest"],
                          options["confirm_identity_matches"]), (True, DIGEST, True))
        self.assertEqual(result.log.events, ["operator_confirmed_plan"])
        self.assertNotIn("reviewed_preview", result.log.events)

    def test_matches_are_not_confirmed_unless_asked(self):
        result = self.run_import("--plan-digest", DIGEST, preview={"status": "complete"})
        self.assertFalse(result.calls[0].kwargs["confirm_identity_matches"])

    def test_additions_to_existing_private_channels_are_confirmed_only_when_asked(self):
        asked = self.run_import("--plan-digest", DIGEST, "--confirm-private-channel-additions",
                                preview={"status": "complete"})
        self.assertEqual((asked.calls[0].kwargs["confirm_private_additions"],
                          asked.calls[0].kwargs["confirm_identity_matches"]), (True, False))
        plain = self.run_import("--plan-digest", DIGEST, preview={"status": "complete"})
        self.assertFalse(plain.calls[0].kwargs["confirm_private_additions"])

    def test_channel_adoption_is_confirmed_by_the_ids_named_or_all(self):
        ids = "c" * 26 + "," + "d" * 26
        for given, expected in ((ids, ["c" * 26, "d" * 26]), ("all", "all"), (None, None)):
            with self.subTest(given=given):
                arguments = ("--confirm-channel-adoption", given) if given else ()
                result = self.run_import("--plan-digest", DIGEST, *arguments, preview={"status": "complete"})
                self.assertEqual(result.calls[0].kwargs["confirm_channel_adoption"], expected)

    def test_the_hint_names_the_channels_to_confirm(self):
        listed = [{"target_channel_id": "d" * 26}, {"target_channel_id": "c" * 26}]
        errors = self.run_import(preview={**PREVIEW, "adoption_candidates": listed}).errors
        self.assertIn("--confirm-channel-adoption " + "d" * 26 + "," + "c" * 26 + " (after checking the 2 channels listed above)",
                      errors)
        carried = self.run_import("--confirm-channel-adoption", "all", preview={**PREVIEW, "adoption_candidates": listed}).errors
        self.assertNotIn("--confirm-channel-adoption " + "d", carried)

    def test_a_malformed_digest_is_refused_before_any_work(self):
        for value in ("abc", "A" * 64, ""):
            with self.subTest(value=value):
                with self.assertRaisesRegex(MigrationError, "invalid_plan_digest"):
                    self.run_import("--plan-digest", value)


class ServerImportCommand(unittest.TestCase):
    def run_server_import(self, *arguments, result=PREVIEW):
        ns = cli.parser().parse_args(["server-import", "/srv/private/archive.zip", *arguments])
        errors = io.StringIO()
        with patch("slack_cli.server_import.server_import", return_value=result) as run, \
             patch("slack_cli.operator_remote.import_remote", return_value=result) as remote, \
             patch.object(cli_actions.auth, "ensure", return_value=CREDENTIAL), \
             patch.object(cli_actions, "output"), contextlib.redirect_stderr(errors):
            code = cli_actions.server_import_command(ns, Log())
        return SimpleNamespace(code=code, local=run, remote=remote, errors=errors.getvalue())

    def test_execute_without_a_digest_is_refused_locally_and_remotely(self):
        for extra in ((), ("--ssh-host", "operator-host")):
            with self.subTest(extra=extra):
                with self.assertRaisesRegex(MigrationError, "server_import_plan_digest_required"):
                    self.run_server_import("--execute", *extra)

    def test_a_preview_tells_the_operator_how_to_execute_exactly_that_plan(self):
        result = self.run_server_import()
        self.assertEqual(result.code, 0)
        self.assertIn("--execute --plan-digest " + DIGEST, result.errors)
        options = result.local.call_args.kwargs
        self.assertEqual((options["execute"], options["expected_plan_digest"]), (False, None))

    def test_the_operators_hint_names_the_flags_too(self):
        preview = {**PREVIEW, "unconfirmed_identity_matches": [{"slack_id": "U1"}], "missing_attachments": 2}
        self.assertIn("--execute --plan-digest " + DIGEST + " --confirm-identity-matches (after checking the 1 match listed"
                      " above) --allow-missing-attachments (2 files unavailable)", self.run_server_import(result=preview).errors)

    def test_an_execution_carries_the_digest_and_the_confirmation(self):
        result = self.run_server_import("--execute", "--plan-digest", DIGEST, "--confirm-identity-matches",
                                        result={"status": "complete"})
        options = result.local.call_args.kwargs
        self.assertEqual((options["execute"], options["expected_plan_digest"],
                          options["confirm_identity_matches"]), (True, DIGEST, True))
        self.assertEqual(result.errors, "")

    def test_the_remote_route_forwards_both(self):
        result = self.run_server_import("--ssh-host", "operator-host", "--execute", "--plan-digest", DIGEST,
                                        "--confirm-identity-matches", result={"status": "complete"})
        options = result.remote.call_args.kwargs
        self.assertEqual((options["expected_plan_digest"], options["confirm_identity_matches"]), (DIGEST, True))

    def test_the_additions_confirmation_reaches_the_local_and_the_remote_route(self):
        for extra, route in (((), "local"), (("--ssh-host", "operator-host"), "remote")):
            with self.subTest(route=route):
                result = self.run_server_import(*extra, "--execute", "--plan-digest", DIGEST,
                                                "--confirm-private-channel-additions", result={"status": "complete"})
                options = getattr(result, route).call_args.kwargs
                self.assertEqual((options["confirm_private_additions"], options["confirm_identity_matches"]),
                                 (True, False))

    def test_the_channel_confirmation_reaches_both_routes_and_the_remote_command_line(self):
        ids = "c" * 26 + "," + "d" * 26
        for extra, route in (((), "local"), (("--ssh-host", "operator-host"), "remote")):
            with self.subTest(route=route):
                result = self.run_server_import(*extra, "--execute", "--plan-digest", DIGEST, "--confirm-channel-adoption", ids,
                                                result={"status": "complete"})
                self.assertEqual(getattr(result, route).call_args.kwargs["confirm_channel_adoption"], ["c" * 26, "d" * 26])
        from slack_cli.operator_remote import remote_command
        command = remote_command("/srv/private/archive.zip", host="operator-host", execute=True, expected_plan_digest=DIGEST,
                                 confirm_channel_adoption=["c" * 26, "d" * 26])[-1]
        self.assertIn("--confirm-channel-adoption " + ids, command)
        self.assertIn("--confirm-channel-adoption all", remote_command(
            "/srv/private/archive.zip", host="operator-host", execute=True, expected_plan_digest=DIGEST,
            confirm_channel_adoption="all")[-1])
        for bad in (["not an id"], ["c" * 26 + "; rm -rf /"], [], 5):
            with self.subTest(bad=bad), self.assertRaises(MigrationError):
                remote_command("/srv/private/archive.zip", host="operator-host", execute=True, expected_plan_digest=DIGEST,
                               confirm_channel_adoption=bad or [""])

    def test_the_remote_command_line_carries_the_additions_confirmation(self):
        from slack_cli.operator_remote import remote_command
        command = remote_command("/srv/private/archive.zip", host="operator-host", execute=True,
                                 expected_plan_digest=DIGEST, confirm_private_additions=True)[-1]
        self.assertIn("--execute --plan-digest " + DIGEST + " --confirm-private-channel-additions", command)
        self.assertNotIn("--confirm-identity-matches", command)

    def test_the_remote_command_line_names_the_reviewed_plan(self):
        from slack_cli.operator_remote import remote_command
        command = remote_command("/srv/private/archive.zip", host="operator-host", execute=True,
                                 expected_plan_digest=DIGEST, confirm_identity_matches=True)[-1]
        self.assertIn("--execute --plan-digest " + DIGEST + " --confirm-identity-matches", command)
        preview = remote_command("/srv/private/archive.zip", host="operator-host",
                                 expected_plan_digest=DIGEST, confirm_identity_matches=True)[-1]
        self.assertNotIn("--plan-digest", preview)
        with self.assertRaisesRegex(MigrationError, "invalid_plan_digest"):
            remote_command("/srv/private/archive.zip", host="operator-host", execute=True,
                           expected_plan_digest="x; rm -rf /")


if __name__ == "__main__":
    unittest.main()
