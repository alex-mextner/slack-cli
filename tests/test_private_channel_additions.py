"""A forged archive cannot add its author to a private channel that already exists unless a person says so."""
from unittest.mock import patch
import unittest

import test_importer
from test_native_preflight import EmptyDestination
from slack_cli import importer
from slack_cli.migration_common import MigrationError, timestamp

WORKSPACE, SOURCE, TS = "TTEST01", "CPRIV01", "1700000010.000001"
TEAM = {"id": "t" * 26, "name": "glide-vc"}
CHANNEL = "c" * 26
MARKER = "Historical Slack workspace " + WORKSPACE + " conversation " + SOURCE
MAPPING = {"UONE": "one", "UTWO": "two"}


class Passed(Exception):
    """Raised by a stand-in for the first step after the confirmation gates."""


class Destination(EmptyDestination):
    """glide-vc holding one channel that an earlier import made: no creator, the import's purpose marker."""

    def __init__(self, users, kind="P", present=True, members=("m1",)):
        super().__init__(users)
        self.present, self.member_ids = present, list(members)
        self.channel = {"id": CHANNEL, "team_id": TEAM["id"], "type": kind, "name": "launch",
                        "display_name": "launch", "purpose": MARKER, "creator_id": "", "delete_at": 0}
        self.stored = [{"id": "p" * 26, "channel_id": CHANNEL, "create_at": timestamp(TS)[1], "user_id": "m1",
                        "message": "launch plan", "update_at": 0,
                        "props": {"chatapp_slack_import": {"workspace_id": WORKSPACE, "channel_id": SOURCE,
                                                           "ts": TS, "user_id": "UONE"}}}]

    def channels(self):
        return [dict(self.channel)] if self.present else []

    def members(self, cid):
        return [{"user_id": uid} for uid in self.member_ids]

    def posts(self, cid):
        return iter([dict(row) for row in self.stored if row["channel_id"] == cid])

    def request(self, method, path, data=None, raw=False):
        if path == "/teams/name/glide-vc":
            self.calls.append((method, path))
            return TEAM
        if path.startswith("/teams/" + TEAM["id"] + "/members/"):
            self.calls.append((method, path))
            return {"delete_at": 0}
        return super().request(method, path, data, raw)


class PrivateChannelAdditions(unittest.TestCase):
    def setUp(self):
        self.fixture = test_importer.ImportTests("test_inspection_is_self_contained")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.fixture.manifest["message_count"] = 3
        self.fixture.conversations.append({"id": SOURCE, "type": "Private Channel", "name": "launch",
                                           "members": ["UONE", "UTWO"]})
        self.fixture.messages.append({"channel_id": SOURCE, "ts": TS, "user_id": "UONE", "text": "launch plan",
                                      "files": [], "reactions": []})
        self.fixture.write()

    def run_import(self, client, execute, **options):
        with patch.object(importer, "Mattermost", return_value=client):
            return importer.import_archive(
                self.fixture.source, client.origin, client.token, execute=execute, identity_map=MAPPING,
                state_dir=self.fixture.root / "state", **options)

    def test_a_person_added_to_an_existing_private_channel_is_listed_and_waits_for_confirmation(self):
        client = Destination(self.fixture.targets())
        plan = self.run_import(client, False)
        self.assertEqual(plan["private_channel_additions"], [
            {"channel_id": SOURCE, "channel_name": "launch", "target_channel_id": CHANNEL, "usernames": ["two"]}])
        with self.assertRaisesRegex(MigrationError, "private_channel_additions_unconfirmed") as caught:
            self.run_import(client, True, expected_plan_digest=plan["plan_digest"])
        self.assertEqual(caught.exception.details, {"count": 1, "channels": 1})
        self.assertTrue(all(method == "GET" for method, _ in client.calls))

    def test_confirming_lets_the_reviewed_plan_proceed(self):
        client = Destination(self.fixture.targets())
        digest = self.run_import(client, False)["plan_digest"]
        with patch.object(importer.ImportSession, "prepare_updates", side_effect=Passed):
            with self.assertRaises(Passed):
                self.run_import(client, True, expected_plan_digest=digest, confirm_private_additions=True)

    def test_the_confirmation_is_part_of_what_the_digest_covers(self):
        client = Destination(self.fixture.targets())
        first = self.run_import(client, False)
        client.member_ids = ["m1", "m2"]
        second = self.run_import(client, False)
        self.assertEqual(second["private_channel_additions"], [])
        self.assertNotEqual(first["plan_digest"], second["plan_digest"])

    def test_a_channel_this_import_creates_needs_no_confirmation(self):
        plan = self.run_import(Destination(self.fixture.targets(), present=False), False)
        self.assertEqual(plan["private_channel_additions"], [])
        self.assertGreater(plan["membership_changes"], 0)

    def test_a_public_channel_needs_no_confirmation(self):
        self.fixture.conversations[-1]["type"] = "Public Channel"
        self.fixture.write()
        plan = self.run_import(Destination(self.fixture.targets(), kind="O"), False)
        self.assertEqual(plan["private_channel_additions"], [])
        self.assertEqual(plan["membership_changes"], 1)


if __name__ == "__main__":
    unittest.main()
