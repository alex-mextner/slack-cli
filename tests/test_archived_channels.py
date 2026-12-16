"""A conversation Slack archived is imported as an archived channel, which takes no members."""
import unittest

from test_membership_plan import Target
from slack_cli.import_bundle import user_records
from slack_cli.import_memberships import (
    apply_memberships, archived_channels, membership_changes, membership_plan)
from slack_cli.import_verify import verify_access
from slack_cli.migration_common import MigrationError


def plan(source_id, name, *, archived=False, target_id=None):
    row = {"kind": "channel", "type": "O", "source_id": source_id, "name": name, "team": "glide-vc",
           "members": ["UO", "UM"], "archived": archived}
    if target_id:
        row["target_id"] = target_id
    return row


class ArchivedChannels(unittest.TestCase):
    def setUp(self):
        self.client = Target()
        self.client.current.update({"live": set(), "old": set()})
        self.team = {"id": "team", "name": "glide-vc"}
        self.users = {"UO": {"id": "owner", "username": "owner", "disabled": False},
                      "UM": {"id": "member", "username": "member", "disabled": False}}
        self.plans = {"CLIVE": plan("CLIVE", "live", target_id="live"),
                      "COLD": plan("COLD", "old", archived=True, target_id="old")}

    def test_no_member_is_planned_for_an_archived_channel(self):
        planned = {(row["source_id"], uid) for row, uid in membership_changes(self.client, self.plans, self.users)}
        self.assertEqual({source for source, _ in planned}, {"CLIVE"})

    def test_the_plan_and_its_execution_never_touch_an_archived_channel(self):
        approved = membership_plan(self.client, self.plans, self.users, self.team, self.client.users())
        self.assertEqual({row["channel_id"] for row in approved["memberships"]}, {"CLIVE"})
        apply_memberships(self.client, self.plans, self.users, self.team, approved)
        self.assertEqual([path for path, _ in self.client.writes if path.startswith("/channels/")],
                         ["/channels/live/members"] * 2)
        self.assertEqual(self.client.current["old"], set())

    def test_access_is_not_expected_of_an_archived_channel_but_of_a_live_one(self):
        self.plans["CLIVE"]["target_id"] = "live"
        with self.assertRaisesRegex(MigrationError, "public_membership_missing"):
            verify_access(self.client, {"CLIVE": self.plans["CLIVE"]}, self.users)
        # Not counted as verified either: nothing about its access is checked at all.
        self.assertEqual(verify_access(self.client, {"COLD": self.plans["COLD"]}, self.users), 0)

    def test_an_archived_channel_that_does_not_exist_is_still_an_error(self):
        missing = plan("CGONE", "gone", archived=True)
        with self.assertRaisesRegex(MigrationError, "destination_channel_missing"):
            verify_access(self.client, {"CGONE": missing}, self.users)

    def test_the_preview_lists_them(self):
        self.assertEqual(archived_channels(self.plans), [{"channel_id": "COLD", "channel_name": "old", "members": 2}])
        self.assertEqual(archived_channels({"CLIVE": self.plans["CLIVE"]}), [])

    def test_a_new_historical_account_is_not_added_to_an_archived_channel_by_the_bundle(self):
        users = {"UM": {"new": True, "username": "slack-um", "email": "um.t@slack-import.invalid",
                        "display_name": "M"}}
        channels = {"CLIVE": plan("CLIVE", "live"), "COLD": plan("COLD", "old", archived=True)}
        record = next(user_records(users, channels))["user"]
        self.assertEqual([row["name"] for row in record["teams"][0]["channels"]], ["live"])


if __name__ == "__main__":
    unittest.main()
