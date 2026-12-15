"""Legacy source IDs need workspace proof before reusing a renamed destination."""
from copy import deepcopy
from types import SimpleNamespace
import unittest

from slack_cli.import_channels import channel_plans, channel_record
from slack_cli.import_target import bind_channels, scan_posts, verify_channel_workspaces
from slack_cli.migration_common import MigrationError, timestamp

WORKSPACE, SOURCE = "TEXAMPLE1", "CCANVAS01"
TEAM = {"id": "t"*26, "name": "glide-vc"}
OWNER, MEMBER = "u"*26, "v"*26
TARGET = {"id": "c"*26, "team_id": TEAM["id"], "type": "P",
          "name": "legacy-canvas-name", "purpose": "Historical Slack conversation " + SOURCE}
USERS = {"UOWNER01": {"id": OWNER, "username": "owner"},
         "UMEMBER1": {"id": MEMBER, "username": "member"}}


def post(workspace=WORKSPACE, *, channel=SOURCE, target=TARGET["id"], ts="1700000000.000001"):
    return {"id": "p"*26, "channel_id": target, "create_at": timestamp(ts)[1],
            "props": {"chatapp_slack_import": {
                "workspace_id": workspace, "channel_id": channel, "ts": ts}}}


class Client:
    def __init__(self):
        self.regular = [deepcopy(TARGET)]
        self.current_members = [OWNER, MEMBER]
        self.saved_posts = [post()]
        self.requests = []

    def channels(self):
        return deepcopy(self.regular)

    def request(self, method, path, *_args):
        self.requests.append((method, path))
        assert method == "GET" and path == "/users/" + OWNER + "/channels"
        return []

    def members(self, _cid):
        return [{"user_id": uid} for uid in self.current_members]

    def posts(self, cid):
        return iter(deepcopy([row for row in self.saved_posts if row["channel_id"] == cid]))


class LegacyChannelBindingTests(unittest.TestCase):
    def setUp(self):
        self.client = Client()
        self.archive = SimpleNamespace(
            workspace=WORKSPACE, owner="UOWNER01",
            messages={(SOURCE, "1700000000.000001"): {}},
            conversations={SOURCE: {"id": SOURCE, "name": "current-source-name",
                                   "type": "Private Channel",
                                   "members": ["UOWNER01", "UMEMBER1"]}})
        self.plans = channel_plans(self.archive, USERS, TEAM["name"])

    def bind(self):
        bind_channels(self.client, self.archive, USERS, self.plans, TEAM)
        existing = scan_posts(self.client, WORKSPACE, self.plans)
        changed = verify_channel_workspaces(
            self.client, self.archive, USERS, self.plans, TEAM, existing)
        return existing, changed

    def test_unique_legacy_source_id_and_workspace_proof_reuse_existing_name(self):
        existing, changed = self.bind()
        plan = self.plans[SOURCE]
        self.assertEqual(plan["target_id"], TARGET["id"])
        self.assertEqual(plan["name"], TARGET["name"])
        self.assertEqual(channel_record(plan)["channel"]["name"], TARGET["name"])
        self.assertIn((WORKSPACE, SOURCE, "1700000000.000001"), existing)
        self.assertFalse(changed)
        self.assertTrue(all(method == "GET" for method, _path in self.client.requests))

    def test_name_is_not_adopted_before_workspace_proof(self):
        bind_channels(self.client, self.archive, USERS, self.plans, TEAM)
        plan = self.plans[SOURCE]
        self.assertEqual(plan["target_id"], TARGET["id"])
        self.assertEqual(plan["name"], "current-source-name")
        self.assertTrue(plan["needs_workspace_proof"])

    def test_foreign_workspace_posts_fail_closed(self):
        self.client.saved_posts = [post("TFOREIGN1")]
        with self.assertRaises(MigrationError) as raised:
            self.bind()
        self.assertEqual(raised.exception.code, "legacy_channel_workspace_unverified")
        self.assertEqual(self.plans[SOURCE]["name"], "current-source-name")

    def test_empty_legacy_channel_has_no_workspace_proof(self):
        self.client.saved_posts = []
        with self.assertRaises(MigrationError) as raised:
            self.bind()
        self.assertEqual(raised.exception.code, "legacy_channel_workspace_unverified")

    def test_failed_proof_cannot_be_retried_as_an_already_verified_plan(self):
        bind_channels(self.client, self.archive, USERS, self.plans, TEAM)
        for _attempt in range(2):
            with self.assertRaises(MigrationError) as raised:
                verify_channel_workspaces(
                    self.client, self.archive, USERS, self.plans, TEAM, {})
            self.assertEqual(raised.exception.code, "legacy_channel_workspace_unverified")

    def test_a_marker_for_a_message_the_archive_does_not_describe_proves_nothing(self):
        # A member can post, and mark the post with any channel and a time that is the post's
        # own, but only an administrator can make that time one of the archive's past times.
        self.client.saved_posts = [post(ts="1700000999.000001")]
        with self.assertRaises(MigrationError) as raised:
            self.bind()
        self.assertEqual(raised.exception.code, "legacy_channel_workspace_unverified")

    def test_wrong_source_channel_cannot_prove_binding(self):
        self.client.saved_posts = [post(channel="COTHER01")]
        with self.assertRaises(MigrationError) as raised:
            self.bind()
        self.assertEqual(raised.exception.code, "legacy_channel_workspace_unverified")

    def test_workspace_proof_is_checked_even_for_direct_verify_call(self):
        bind_channels(self.client, self.archive, USERS, self.plans, TEAM)
        with self.assertRaises(MigrationError) as raised:
            verify_channel_workspaces(
                self.client, self.archive, USERS, self.plans, TEAM,
                {("TFOREIGN1", SOURCE, "1700000000.000001"): post("TFOREIGN1")})
        self.assertEqual(raised.exception.code, "legacy_channel_workspace_unverified")

    def test_ambiguous_legacy_source_id_is_fatal(self):
        self.client.regular.append({**TARGET, "id": "d"*26, "name": "second-legacy-name"})
        with self.assertRaises(MigrationError) as raised:
            self.bind()
        self.assertEqual(raised.exception.code, "ambiguous_legacy_destination_channel")

    def test_purpose_must_match_exact_source_id(self):
        self.client.regular[0]["purpose"] += "0"
        bind_channels(self.client, self.archive, USERS, self.plans, TEAM)
        self.assertNotIn("target_id", self.plans[SOURCE])

    def test_candidate_must_belong_to_selected_team(self):
        self.client.regular[0]["team_id"] = "f"*26
        bind_channels(self.client, self.archive, USERS, self.plans, TEAM)
        self.assertNotIn("target_id", self.plans[SOURCE])

    def test_privacy_mismatch_is_fatal(self):
        self.client.regular[0]["type"] = "O"
        with self.assertRaises(MigrationError) as raised:
            self.bind()
        self.assertEqual(raised.exception.code, "destination_channel_privacy_mismatch")

    def test_existing_extra_private_member_is_fatal(self):
        self.client.current_members.append("x"*26)
        with self.assertRaises(MigrationError) as raised:
            self.bind()
        self.assertEqual(raised.exception.code, "private_channel_membership_conflict")

    def test_existing_named_legacy_binding_still_works(self):
        self.plans[SOURCE]["name"] = TARGET["name"]
        existing, changed = self.bind()
        self.assertEqual(self.plans[SOURCE]["target_id"], TARGET["id"])
        self.assertEqual(len(existing), 1)
        self.assertFalse(changed)


class PurposeTokenTests(unittest.TestCase):
    """The purpose marker names a source conversation as a whole token, not as a prefix."""

    SCOPED = "slack-" + WORKSPACE.lower() + "-" + SOURCE.lower()
    MARKER = "Historical Slack workspace " + WORKSPACE + " conversation " + SOURCE

    def setUp(self):
        self.archive = SimpleNamespace(
            workspace=WORKSPACE, owner="UOWNER01",
            conversations={SOURCE: {"id": SOURCE, "name": "current-source-name",
                                   "type": "Private Channel", "members": ["UOWNER01", "UMEMBER1"]}})
        self.plans = channel_plans(self.archive, USERS, TEAM["name"])
        self.client = Client()

    def channel(self, name, purpose, identifier):
        return {**TARGET, "id": identifier * 26, "name": name, "purpose": purpose}

    def bind(self, *channels):
        self.client.regular = list(channels)
        bind_channels(self.client, self.archive, USERS, self.plans, TEAM)
        return self.plans[SOURCE]

    def test_a_channel_with_the_scoped_name_but_marked_for_a_longer_id_is_not_bound(self):
        with self.assertRaises(MigrationError) as raised:
            self.bind(self.channel("current-source-name", "an unrelated purpose", "a"),
                      self.channel(self.SCOPED, self.MARKER + "0", "b"))
        self.assertEqual(raised.exception.code, "unbound_destination_channel")

    def test_a_note_after_the_marker_still_binds_the_channel(self):
        plan = self.bind(self.channel("current-source-name", self.MARKER + " - renamed by hand", "a"))
        self.assertEqual(plan["target_id"], "a" * 26)

    def test_a_marker_inside_a_longer_word_is_not_a_marker(self):
        for purpose in ("X" + self.MARKER, self.MARKER + "X"):
            with self.subTest(purpose=purpose):
                self.plans = channel_plans(self.archive, USERS, TEAM["name"])
                plan = self.bind(self.channel("current-source-name", purpose, "a"))
                self.assertNotIn("target_id", plan)  # a new, scoped channel, not this one
                self.assertEqual(plan["name"], self.SCOPED)

    def test_the_older_marker_is_read_the_same_way(self):
        legacy = "Historical Slack conversation " + SOURCE
        plan = self.bind(self.channel("current-source-name", legacy + " (kept)", "a"))
        self.assertTrue(plan["needs_workspace_proof"])
        self.plans = channel_plans(self.archive, USERS, TEAM["name"])
        plan = self.bind(self.channel("current-source-name", legacy + "0", "a"))
        self.assertNotIn("target_id", plan)


if __name__ == "__main__":
    unittest.main()
