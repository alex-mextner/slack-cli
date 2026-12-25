"""A channel an earlier import made is adopted by an archive only when something shows it is that archive's."""
from types import SimpleNamespace
import json
import unittest

from slack_cli.import_channels import channel_plans
from slack_cli.import_target import (
    adoption_candidates, bind_channels, require_confirmed_adoption, scan_posts, verify_channel_workspaces)
from slack_cli.migration_common import MigrationError
from slack_cli.operator_isolation import _describe, _plain, _rebuild
from test_channel_legacy_binding import Client, OWNER, SOURCE, TARGET, TEAM, USERS, WORKSPACE, post

SCOPED = "slack-" + WORKSPACE.lower() + "-" + SOURCE.lower()
MARKER = "Historical Slack workspace " + WORKSPACE + " conversation " + SOURCE


class CreatorlessChannels(unittest.TestCase):
    """The bulk importer records no creator: every channel of every earlier import looks like this."""

    def setUp(self):
        self.client = Client()
        self.messages = {(SOURCE, "1700000000.000001"): {}}
        self.conversations = {SOURCE: {"id": SOURCE, "name": "engineering", "type": "Public Channel",
                                       "members": ["UOWNER01", "UMEMBER1"]}}

    def plan(self, *channels, posts=(), confirmed=(), declined=()):
        archive = SimpleNamespace(workspace=WORKSPACE, owner="UOWNER01", messages=self.messages, conversations=self.conversations)
        plans = channel_plans(archive, USERS, TEAM["name"])
        self.client.regular, self.client.saved_posts = list(channels), list(posts)
        bind_channels(self.client, archive, USERS, plans, TEAM)
        existing = scan_posts(self.client, WORKSPACE, plans)
        verify_channel_workspaces(self.client, archive, USERS, plans, TEAM, existing, operator_id=OWNER,
                                  declined=declined)
        require_confirmed_adoption(adoption_candidates(plans), confirmed)
        return plans[SOURCE]

    def channel(self, name, identifier, creator=""):
        return {**TARGET, "id": identifier * 26, "name": name, "type": "O", "creator_id": creator, "purpose": MARKER}

    def test_an_archive_with_messages_for_it_cannot_take_it_without_a_post_of_its_own(self):
        # Nor does it make a second channel next to it: the import stops and names it.
        with self.assertRaises(MigrationError) as raised:
            self.plan(self.channel("engineering", "a"))
        self.assertEqual(raised.exception.code, "channel_adoption_unconfirmed")
        self.assertEqual(raised.exception.details["channel_ids"], ["a" * 26])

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
        self.assertEqual(raised.exception.code, "channel_adoption_unconfirmed")
        self.assertEqual(raised.exception.details["channel_ids"], ["b" * 26])

    def test_a_scoped_channel_that_holds_a_post_of_this_archive_is_found_again(self):
        # The first run could not use the plain channel and made the scoped one; a rerun finds it by
        # the posts it holds, although they were not scanned when the plain channel was looked at.
        plan = self.plan(self.channel("engineering", "a"), self.channel(SCOPED, "b"),
                         posts=[post(target="b" * 26)])
        self.assertEqual(plan["target_id"], "b" * 26)

    def test_declining_a_channel_asks_about_the_next_and_then_makes_a_new_one(self):
        channels = self.channel("engineering", "a"), self.channel(SCOPED, "b")
        self.assertEqual(self.plan(*channels, confirmed="all")["target_id"], "a" * 26)
        with self.assertRaises(MigrationError) as raised:
            self.plan(*channels, declined=["a" * 26])
        self.assertEqual(raised.exception.details["channel_ids"], ["b" * 26])
        plan = self.plan(*channels, declined=["a" * 26, "b" * 26])
        self.assertEqual(plan["name"], SCOPED + "-2")
        self.assertNotIn("target_id", plan)
        # Once the history is in that one, a rerun finds it without being told again.
        plan = self.plan(*channels, self.channel(SCOPED + "-2", "d"), posts=[post(target="d" * 26)])
        self.assertEqual((plan["name"], plan["target_id"]), (SCOPED + "-2", "d" * 26))

    def test_only_exactly_the_listed_channels_can_be_confirmed(self):
        for confirmed in ((), ["b" * 26]):
            with self.subTest(confirmed=confirmed), self.assertRaises(MigrationError) as raised:
                self.plan(self.channel("engineering", "a"), confirmed=confirmed)
            self.assertEqual(raised.exception.code, "channel_adoption_unconfirmed")
        with self.assertRaises(MigrationError) as raised:
            self.plan(self.channel("engineering", "a"), confirmed=["a" * 26, "b" * 26])
        self.assertEqual(raised.exception.code, "channel_adoption_mismatch")
        self.assertEqual(self.plan(self.channel("engineering", "a"), confirmed=["a" * 26])["target_id"], "a" * 26)

    def test_any_number_of_channels_can_be_confirmed(self):
        rows = [{"channel_id": f"{number:026d}", "name": "c", "reason": "r"} for number in range(250)]
        require_confirmed_adoption(rows, [row["channel_id"] for row in rows])
        with self.assertRaises(MigrationError) as raised:
            require_confirmed_adoption(rows, [row["channel_id"] for row in rows[1:]])
        self.assertEqual(raised.exception.details["channel_ids"], [rows[0]["channel_id"]])

    def test_the_sentence_that_names_the_channels_survives_the_worker_that_gave_up_root(self):
        # The operator route previews in a worker; only the code and the details cross to the parent, as JSON.
        with self.assertRaises(MigrationError) as raised:
            self.plan(self.channel("engineering", "a"))
        rebuilt = _rebuild(json.loads(json.dumps(_describe(raised.exception), default=_plain)))
        self.assertEqual(str(rebuilt), str(raised.exception))
        self.assertIn("#engineering (" + "a" * 26 + "): no recorded creator", str(rebuilt))

    def test_every_blocked_channel_is_named_at_once_not_one_per_rerun(self):
        other = "COTHER002"
        self.messages[(other, "1700000000.000001")] = {}
        self.conversations[other] = {"id": other, "name": "ops", "type": "Public Channel", "members": ["UOWNER01", "UMEMBER1"]}
        marked = {**self.channel("ops", "c"), "purpose": MARKER.replace(SOURCE, other)}
        with self.assertRaises(MigrationError) as raised:
            self.plan(self.channel("engineering", "a"), marked)
        self.assertEqual(raised.exception.details["channel_ids"], ["a" * 26, "c" * 26])

    def test_a_channel_the_importing_administrator_made_still_needs_no_post(self):
        plan = self.plan(self.channel("engineering", "a", creator=OWNER))
        self.assertEqual(plan["target_id"], "a" * 26)


if __name__ == "__main__":
    unittest.main()
