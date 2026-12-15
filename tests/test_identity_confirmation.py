"""An email written into an archive never attributes history to a live account on its own."""
from unittest.mock import patch
import unittest

import test_importer
from test_native_preflight import EmptyDestination
from slack_cli import importer
from slack_cli.archive_input import Archive
from slack_cli.import_identity import resolve_identities, unconfirmed_matches
from slack_cli.migration_common import MigrationError

CEO = {"id": "m9", "username": "ceo", "email": "ceo@example.test", "delete_at": 0}


class Passed(Exception):
    """Raised by a stand-in for the first step after the confirmation gate."""


class Fixture(unittest.TestCase):
    def setUp(self):
        self.fixture = test_importer.ImportTests("test_inspection_is_self_contained")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)

    def resolve(self, targets, mapping=None):
        with Archive(self.fixture.source) as source:
            return resolve_identities(source, targets, mapping)

    def with_forged_author(self):
        """UEVIL is a stranger whose users.json entry claims the CEO's email address."""
        self.fixture.users.append({"id": "UEVIL", "email": CEO["email"], "kind": "human"})
        self.fixture.messages[0]["text"] = "hello <@UEVIL>"
        self.fixture.write()
        return self.fixture.targets() + [CEO]


class MatchBasis(Fixture):
    def test_email_matches_of_active_accounts_are_listed_for_confirmation(self):
        users = self.resolve(self.fixture.targets())
        self.assertEqual({user["basis"] for user in users.values()}, {"archive_email"})
        self.assertEqual(unconfirmed_matches(users), [
            {"slack_id": "UONE", "username": "one", "email": "one@example.test"},
            {"slack_id": "UTWO", "username": "two", "email": "two@example.test"}])

    def test_a_forged_email_for_a_stranger_is_listed_with_the_account_it_would_use(self):
        users = self.resolve(self.with_forged_author())
        self.assertIn({"slack_id": "UEVIL", "username": "ceo", "email": "ceo@example.test"},
                      unconfirmed_matches(users))

    def test_naming_the_account_in_the_map_is_the_confirmation(self):
        users = self.resolve(self.with_forged_author(), {"UONE": "one", "UTWO": "two", "UEVIL": "ceo"})
        self.assertEqual({user["basis"] for user in users.values()}, {"identity_map"})
        self.assertEqual(unconfirmed_matches(users), [])

    def test_a_pinned_account_id_confirms_the_email_match_it_agrees_with(self):
        users = self.resolve(self.fixture.targets(), {"UONE": {"target_existing_user_id": "m1"}})
        self.assertEqual(users["UONE"]["basis"], "identity_map")
        self.assertEqual([row["slack_id"] for row in unconfirmed_matches(users)], ["UTWO"])

    def test_a_disabled_account_matched_by_email_needs_no_confirmation(self):
        targets = self.fixture.targets()
        targets[0] = {**targets[0], "delete_at": 5}
        users = self.resolve(targets)
        self.assertEqual(users["UONE"]["basis"], "archive_email")
        self.assertEqual([row["slack_id"] for row in unconfirmed_matches(users)], ["UTWO"])

    def test_historical_and_new_accounts_are_never_listed(self):
        history = {"id": "m5", "username": "slack-uone", "delete_at": 1,
                   "email": "uone.ttest01@slack-import.invalid"}
        users = self.resolve([history])
        self.assertEqual((users["UONE"]["basis"], users["UTWO"]["basis"]), ("historical_account", "new"))
        self.assertEqual(unconfirmed_matches(users), [])


class PlanAndGate(Fixture):
    def setUp(self):
        super().setUp()
        self.client = EmptyDestination(self.fixture.targets())

    def run_import(self, execute, **options):
        with patch.object(importer, "Mattermost", return_value=self.client):
            return importer.import_archive(
                self.fixture.source, self.client.origin, self.client.token, execute=execute,
                state_dir=self.fixture.root / "state", **options)

    def test_the_preview_lists_the_matches_and_the_digest_covers_them(self):
        plan = self.run_import(False)
        self.assertEqual([row["slack_id"] for row in plan["unconfirmed_identity_matches"]], ["UONE", "UTWO"])
        self.fixture.users[1]["email"] = "other@example.test"
        self.fixture.write()
        changed = self.run_import(False)
        self.assertEqual([row["slack_id"] for row in changed["unconfirmed_identity_matches"]], ["UONE"])
        self.assertNotEqual(changed["plan_digest"], plan["plan_digest"])

    def test_the_digest_does_not_depend_on_the_address_the_server_was_reached_by(self):
        first = self.run_import(False)
        self.client.origin = "http://127.0.0.1:18074"
        second = self.run_import(False)
        self.assertNotEqual(first["server"], second["server"])
        self.assertEqual(first["plan_digest"], second["plan_digest"])

    def test_execution_stops_at_unconfirmed_matches_before_any_write(self):
        digest = self.run_import(False)["plan_digest"]
        with self.assertRaisesRegex(MigrationError, "identity_match_unconfirmed") as caught:
            self.run_import(True, expected_plan_digest=digest)
        self.assertEqual(caught.exception.details, {"count": 2})
        self.assertTrue(all(method == "GET" for method, _ in self.client.calls))

    def test_confirming_lets_the_reviewed_plan_proceed(self):
        digest = self.run_import(False)["plan_digest"]
        with patch.object(importer.ImportSession, "prepare_updates", side_effect=Passed):
            with self.assertRaises(Passed):
                self.run_import(True, expected_plan_digest=digest, confirm_identity_matches=True)

    def test_a_reviewed_identity_map_needs_no_separate_confirmation(self):
        mapping = {"UONE": "one", "UTWO": "two"}
        digest = self.run_import(False, identity_map=mapping)["plan_digest"]
        with patch.object(importer.ImportSession, "prepare_updates", side_effect=Passed):
            with self.assertRaises(Passed):
                self.run_import(True, expected_plan_digest=digest, identity_map=mapping)

    def test_the_default_call_is_a_read_only_preview(self):
        with patch.object(importer, "Mattermost", return_value=self.client):
            plan = importer.import_archive(self.fixture.source, self.client.origin, self.client.token,
                                           state_dir=self.fixture.root / "state")
        self.assertFalse(plan["execute"])
        self.assertTrue(all(method == "GET" for method, _ in self.client.calls))

    def test_execution_needs_the_digest_of_a_reviewed_plan_before_any_request(self):
        with patch.object(importer, "Mattermost") as factory:
            with self.assertRaisesRegex(MigrationError, "import_plan_digest_required"):
                importer.import_archive(self.fixture.source, self.client.origin, self.client.token,
                                        execute=True, confirm_identity_matches=True,
                                        state_dir=self.fixture.root / "state")
        factory.assert_not_called()

    def test_a_different_plan_is_refused_before_the_confirmation_is_considered(self):
        with self.assertRaisesRegex(MigrationError, "import_plan_changed"):
            self.run_import(True, expected_plan_digest="0" * 64, confirm_identity_matches=True)


if __name__ == "__main__":
    unittest.main()
