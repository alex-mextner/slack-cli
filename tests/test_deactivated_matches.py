"""An email in an archive never attributes history to a deactivated account without confirmation."""
import unittest

from test_identity_confirmation import CEO, Fixture
from slack_cli.import_identity import unconfirmed_matches

FORMER_EMPLOYEE = {**CEO, "delete_at": 1700000000000}


class DeactivatedAccounts(Fixture):
    def test_an_email_match_to_a_deactivated_account_is_listed_like_any_other(self):
        targets = self.fixture.targets()
        targets[0] = {**targets[0], "delete_at": 5}
        users = self.resolve(targets)
        self.assertEqual(users["UONE"]["basis"], "archive_email")
        self.assertIn({"slack_id": "UONE", "username": "one", "email": "one@example.test", "deactivated": True},
                      unconfirmed_matches(users))

    def test_a_forged_email_for_a_former_employee_waits_for_a_person(self):
        self.fixture.users.append({"id": "UEVIL", "email": FORMER_EMPLOYEE["email"], "kind": "human"})
        self.fixture.messages[0]["text"] = "hello <@UEVIL>"
        self.fixture.write()
        users = self.resolve(self.fixture.targets() + [FORMER_EMPLOYEE])
        self.assertIn({"slack_id": "UEVIL", "username": "ceo", "email": "ceo@example.test", "deactivated": True},
                      unconfirmed_matches(users))

    def test_active_matches_keep_their_shape(self):
        users = self.resolve(self.fixture.targets())
        self.assertEqual(unconfirmed_matches(users)[0],
                         {"slack_id": "UONE", "username": "one", "email": "one@example.test"})

    def test_a_real_persons_deactivated_account_is_never_a_historical_match(self):
        # The historical basis only ever finds the placeholder accounts an import itself made:
        # a username of the import's form with a real email address is somebody's own account.
        lookalike = {"id": "m7", "username": "slack-uone", "delete_at": 1, "email": "someone.real@example.test"}
        users = self.resolve([lookalike])
        self.assertEqual((users["UONE"]["basis"], users["UONE"]["new"]), ("new", True))


if __name__ == "__main__":
    unittest.main()
