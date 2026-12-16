"""Which channels the plan would use are listed for confirmation, and which vouch for themselves."""
from types import SimpleNamespace
import unittest

from slack_cli.import_channels import channel_plans
from slack_cli.import_target import adoption_candidates, bind_channels, scan_posts
from slack_cli.importer import require_confirmed_adoptions
from slack_cli.migration_common import MigrationError
from test_channel_legacy_binding import Client, OWNER, SOURCE, TARGET, TEAM, USERS, WORKSPACE, post

MARKER = "Historical Slack workspace " + WORKSPACE + " conversation " + SOURCE
MEMBER = "m" * 26


class Candidates(unittest.TestCase):
    def setUp(self):
        self.client = Client()
        self.messages = {(SOURCE, "1700000000.000001"): {}}

    def plans(self, *channels, posts=(), purpose=MARKER):
        archive = SimpleNamespace(
            workspace=WORKSPACE, owner="UOWNER01", messages=self.messages,
            conversations={SOURCE: {"id": SOURCE, "name": "engineering", "type": "Public Channel",
                                   "members": ["UOWNER01", "UMEMBER1"]}})
        plans = channel_plans(archive, USERS, TEAM["name"])
        self.client.regular = [{**TARGET, "type": "O", "purpose": purpose, **row} for row in channels]
        self.client.saved_posts = list(posts)
        bind_channels(self.client, archive, USERS, plans, TEAM)
        existing = scan_posts(self.client, WORKSPACE, plans)
        self.listed = adoption_candidates(archive, plans, existing, operator_id=OWNER)
        return plans[SOURCE]

    def test_a_channel_nothing_vouches_for_is_listed_with_what_the_destination_says_about_it(self):
        plan = self.plans({"id": "a" * 26, "name": "engineering", "creator_id": "", "create_at": 1700000000123},
                          posts=[post(ts="1700000999.000001", target="a" * 26)])
        self.assertEqual(self.listed, [{
            "target_channel_id": "a" * 26, "channel_name": "engineering", "team": TEAM["name"], "kind": "public",
            "source_id": SOURCE, "creator_id": "", "create_at": 1700000000123, "post_count": 1,
            "reason": "it has no recorded creator (an import made it) and holds no post of this archive"}])
        self.assertEqual((plan["target_id"], plan["adoption_candidate"]), ("a" * 26, True))
        self.assertNotIn("needs_workspace_proof", plan)

    def test_a_channel_a_member_made_is_listed_too_with_its_creator(self):
        self.plans({"id": "a" * 26, "name": "engineering", "creator_id": MEMBER})
        [row] = self.listed
        self.assertEqual((row["creator_id"], row["post_count"]), (MEMBER, 0))
        self.assertIn("created by another account", row["reason"])

    def test_what_vouches_for_itself_is_not_listed(self):
        cases = (("a post of this archive", {"creator_id": MEMBER}, [post(target="a" * 26)]),
                 ("the importing administrator", {"creator_id": OWNER}, []))
        for label, row, posts in cases:
            with self.subTest(label):
                plan = self.plans({"id": "a" * 26, "name": "engineering", **row}, posts=posts)
                self.assertEqual(self.listed, [])
                self.assertNotIn("adoption_candidate", plan)
        self.messages = {("COTHER01", "1700000000.000001"): {}}
        self.plans({"id": "a" * 26, "name": "engineering", "creator_id": ""})
        self.assertEqual(self.listed, [])  # a conversation the archive has no messages for: nothing to inject

    def test_the_older_marker_names_no_workspace_so_it_is_not_this_lists_to_confirm(self):
        plan = self.plans({"id": "a" * 26, "name": "engineering", "creator_id": ""},
                          purpose="Historical Slack conversation " + SOURCE)
        self.assertEqual(self.listed, [])
        self.assertTrue(plan["needs_workspace_proof"])


class Confirmation(unittest.TestCase):
    def test_a_plan_that_lists_no_channel_has_nothing_to_confirm(self):
        for given in (None, [], ["c" * 26], "all", True):
            with self.subTest(given=given):
                require_confirmed_adoptions({"adoption_candidates": []}, given)

    def test_only_the_exact_list_or_all_confirms_listed_channels(self):
        plan = {"adoption_candidates": [{"target_channel_id": "d" * 26}, {"target_channel_id": "c" * 26}]}
        for given in ("all", ["c" * 26, "d" * 26], ("d" * 26, "c" * 26), ["d" * 26, "c" * 26, "c" * 26]):
            with self.subTest(given=given):
                require_confirmed_adoptions(plan, given)
        for given, code in ((None, "unconfirmed"), ([], "unconfirmed"), ("", "unconfirmed"), (["c" * 26], "mismatch"),
                            (["c" * 26, "d" * 26, "e" * 26], "mismatch"), (["c" * 26, 5], "mismatch"), (True, "mismatch"),
                            ("c" * 26, "mismatch"), ([["c" * 26], ["d" * 26]], "mismatch")):
            with self.subTest(given=given):
                with self.assertRaises(MigrationError) as raised:
                    require_confirmed_adoptions(plan, given)
                self.assertEqual(raised.exception.code, "channel_adoption_" + code)
                self.assertEqual(raised.exception.details["channel_ids"], ["c" * 26, "d" * 26])


if __name__ == "__main__":
    unittest.main()
