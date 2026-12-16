"""A channel an earlier import made is adopted by an archive only when something shows it is that archive's."""
from types import SimpleNamespace
import unittest

from slack_cli.import_channels import channel_plans
from slack_cli.import_target import bind_channels, scan_posts, verify_channel_workspaces
from slack_cli.migration_common import MigrationError
from test_channel_legacy_binding import Client, OWNER, SOURCE, TARGET, TEAM, USERS, WORKSPACE, post

SCOPED = "slack-" + WORKSPACE.lower() + "-" + SOURCE.lower()
MARKER = "Historical Slack workspace " + WORKSPACE + " conversation " + SOURCE


class CreatorlessChannels(unittest.TestCase):
    """The bulk importer records no creator: every channel of every earlier import looks like this."""

    def setUp(self):
        self.client = Client()
        self.messages = {(SOURCE, "1700000000.000001"): {}}

    def plan(self, *channels, posts=(), created=()):
        archive = SimpleNamespace(
            workspace=WORKSPACE, owner="UOWNER01", messages=self.messages,
            conversations={SOURCE: {"id": SOURCE, "name": "engineering", "type": "Public Channel",
                                   "members": ["UOWNER01", "UMEMBER1"]}})
        plans = channel_plans(archive, USERS, TEAM["name"])
        self.client.regular, self.client.saved_posts = list(channels), list(posts)
        bind_channels(self.client, archive, USERS, plans, TEAM)
        existing = scan_posts(self.client, WORKSPACE, plans)
        verify_channel_workspaces(self.client, archive, USERS, plans, TEAM, existing, operator_id=OWNER,
                                  created=created)
        return plans[SOURCE]

    def channel(self, name, identifier, creator=""):
        return {**TARGET, "id": identifier * 26, "name": name, "type": "O", "creator_id": creator, "purpose": MARKER}

    def test_an_archive_with_messages_for_it_cannot_take_it_without_a_post_of_its_own(self):
        plan = self.plan(self.channel("engineering", "a"))
        self.assertNotIn("target_id", plan)
        self.assertEqual(plan["name"], SCOPED)

    def test_a_post_of_this_archive_in_it_vouches_for_it(self):
        plan = self.plan(self.channel("engineering", "a"), posts=[post(target="a" * 26)])
        self.assertEqual(plan["target_id"], "a" * 26)

    def test_a_conversation_the_archive_has_no_messages_for_has_nothing_to_inject_and_is_adopted(self):
        self.messages = {("COTHER01", "1700000000.000001"): {}}
        plan = self.plan(self.channel("engineering", "a"))
        self.assertEqual(plan["target_id"], "a" * 26)

    def test_the_scoped_name_is_no_way_round_it(self):
        taken = {**self.channel("engineering", "z"), "purpose": "an ordinary channel", "creator_id": "m" * 26}
        with self.assertRaises(MigrationError) as raised:
            self.plan(taken, self.channel(SCOPED, "b"))
        self.assertEqual(raised.exception.code, "unbound_destination_channel")

    def test_a_scoped_channel_that_holds_a_post_of_this_archive_is_found_again(self):
        # The first run could not use the plain channel and made the scoped one; a rerun finds it by
        # the posts it holds, although they were not scanned when the plain channel was looked at.
        plan = self.plan(self.channel("engineering", "a"), self.channel(SCOPED, "b"),
                         posts=[post(target="b" * 26)])
        self.assertEqual(plan["target_id"], "b" * 26)

    def recorded(self, **changes):
        row = {"source_id": SOURCE, "team": TEAM["name"], "name": "engineering", "type": "O", "job_created_at": 100}
        return [{**row, **changes}]

    def test_a_channel_an_earlier_run_of_this_archive_created_is_adopted_without_a_post(self):
        plan = self.plan({**self.channel("engineering", "a"), "create_at": 200}, created=self.recorded())
        self.assertEqual(plan["target_id"], "a" * 26)

    def test_a_channel_the_record_does_not_describe_is_not_adopted(self):
        cases = (("older than the job", {"create_at": 50}, {}), ("another name", {}, {"name": "other"}),
                 ("another team", {}, {"team": "other-team"}), ("another conversation", {}, {"source_id": "COTHER01"}),
                 ("another kind", {}, {"type": "P"}), ("a member's channel", {"creator_id": "m" * 26}, {}))
        for label, channel, row in cases:
            with self.subTest(label):
                plan = self.plan({**self.channel("engineering", "a"), "create_at": 200, **channel},
                                 created=self.recorded(**row))
                self.assertNotIn("target_id", plan)
                self.assertEqual(plan["name"], SCOPED)

    def test_the_scoped_channel_a_run_created_is_found_again_instead_of_refused(self):
        taken = {**self.channel("engineering", "z", creator="m" * 26), "purpose": "an ordinary channel"}
        scoped = {**self.channel(SCOPED, "b"), "create_at": 200}
        plan = self.plan(taken, scoped, created=self.recorded(name=SCOPED))
        self.assertEqual(plan["target_id"], "b" * 26)
        with self.assertRaises(MigrationError):
            self.plan(taken, scoped)

    def test_a_channel_the_importing_administrator_made_still_needs_no_post(self):
        plan = self.plan(self.channel("engineering", "a", creator=OWNER))
        self.assertEqual(plan["target_id"], "a" * 26)


if __name__ == "__main__":
    unittest.main()
