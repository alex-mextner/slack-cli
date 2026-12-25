"""Native membership changes are previewed, bounded and idempotent."""
import copy
import unittest

from slack_cli.import_memberships import (
    membership_plan, apply_memberships, protected_accounts, verify_accounts,
)
from slack_cli.migration_common import MigrationError


class Target:
    def __init__(self):
        self.profiles = [
            {"id": "owner", "username": "owner", "roles": "system_admin", "email_verified": False},
            {"id": "member", "username": "member", "roles": "system_user", "locale": "fr"},
        ]
        self.current = {"public": set(), "private": {"owner"}}
        self.team_users = {"owner", "member"}
        self.writes = []
        self.default_notices = True

    def me(self):
        return self.profiles[0]

    def users(self):
        return copy.deepcopy(self.profiles)

    def channels(self):
        return [{"id": "town", "name": "town-square", "type": "O", "team_id": "team"}]

    def members(self, channel):
        return [{"user_id": uid} for uid in self.current.get(channel, set())]

    def request(self, method, path, data=None):
        if method == "GET" and path == "/config":
            return {"TeamSettings": {"EnableJoinLeaveMessageByDefault": True},
                    "ServiceSettings": {"ExperimentalEnableDefaultChannelLeaveJoinMessages": self.default_notices}}
        if method == "GET" and path.startswith("/teams/team/members/"):
            if path.rsplit("/", 1)[1] not in self.team_users:
                raise MigrationError("mattermost_api_error", status=404)
            return {"delete_at": 0}
        if method == "POST" and path == "/teams/team/members":
            self.team_users.add(data["user_id"])
            self.writes.append((path, dict(data)))
            return {}
        if method == "POST" and path.startswith("/channels/"):
            self.current[path.split("/")[2]].add(data["user_id"])
            self.writes.append((path, dict(data)))
            return {}
        raise AssertionError((method, path))


class MembershipPlanTests(unittest.TestCase):
    def setUp(self):
        self.client = Target()
        self.team = {"id": "team", "name": "glide-vc"}
        self.users = {
            "UO": {"id": "owner", "username": "owner", "disabled": False},
            "UM": {"id": "member", "username": "member", "disabled": False},
        }
        self.channels = {
            "CONE": {"source_id": "CONE", "kind": "channel", "type": "O", "name": "public", "team": "glide-vc", "target_id": "public", "members": ["UO", "UM"]},
            "CTWO": {"source_id": "CTWO", "kind": "channel", "type": "P", "name": "private", "team": "glide-vc", "target_id": "private", "members": ["UO", "UM"]},
        }

    def preview(self):
        return membership_plan(self.client, self.channels, self.users, self.team, self.client.users())

    def test_preview_declares_exact_native_notice_pairs_without_account_changes(self):
        plan = self.preview()
        self.assertEqual(len(plan["memberships"]), 3)
        self.assertEqual({(x["channel_name"], x["user_id"], x["post_type"]) for x in plan["expected_notices"]}, {
            ("public", "owner", "system_join_channel"),
            ("public", "member", "system_add_to_channel"),
            ("private", "member", "system_add_to_channel"),
        })
        self.assertEqual(self.client.writes, [])
        self.assertFalse(self.client.profiles[0]["email_verified"])

    def test_apply_and_replay_only_add_missing_memberships(self):
        plan = self.preview()
        performed = apply_memberships(self.client, self.channels, self.users, self.team, plan)
        self.assertEqual(len(performed), 3)
        self.assertEqual(len(self.client.writes), 3)
        self.assertEqual(self.preview()["expected_notices"], [])
        self.assertEqual(apply_memberships(self.client, self.channels, self.users, self.team, self.preview()), [])
        self.assertEqual(len(self.client.writes), 3)
        self.assertTrue(all(path.startswith("/channels/") for path, _ in self.client.writes))

    def test_new_team_membership_lists_default_channel_notice(self):
        self.client.team_users.remove("member")
        plan = self.preview()
        self.assertEqual([x["user_id"] for x in plan["team_memberships"]], ["member"])
        expected = [x for x in plan["expected_notices"] if x["channel_name"] == "town-square"]
        self.assertEqual([(x["post_type"], x["actor_id"]) for x in expected], [("system_join_team", "member")])

    def test_guest_and_disabled_members_are_not_widened(self):
        self.client.profiles[1]["roles"] = "system_guest"
        self.client.team_users.remove("member")
        plan = self.preview()
        self.assertEqual([x["post_type"] for x in plan["expected_notices"] if x["user_id"] == "member"], ["system_add_guest_to_chan"] * 2)
        self.users["UM"]["disabled"] = True
        self.assertEqual(len(self.preview()["memberships"]), 1)

    def test_new_unapproved_change_is_rejected_before_mutation(self):
        plan = self.preview()
        self.client.current["private"].clear()
        with self.assertRaisesRegex(MigrationError, "membership_plan_changed"):
            apply_memberships(self.client, self.channels, self.users, self.team, plan)
        self.assertEqual(self.client.writes, [])

    def test_account_authentication_and_roles_are_verified(self):
        before = protected_accounts(self.client.users(), self.users)
        self.client.profiles[0]["update_at"] = 123
        self.assertEqual(verify_accounts(self.client, before), 2)
        for field, value in [("email_verified", True), ("roles", "system_user"), ("auth_service", "gitlab")]:
            original = copy.deepcopy(self.client.profiles)
            self.client.profiles[0][field] = value
            with self.assertRaisesRegex(MigrationError, "existing_account_changed"):
                verify_accounts(self.client, before)
            self.client.profiles = original

    def test_settings_people_change_through_ordinary_use_do_not_fail_a_finished_import(self):
        before = protected_accounts(self.client.users(), self.users)
        self.client.profiles[0].update(
            notify_props={"desktop": "none"}, timezone={"automaticTimezone": "UTC"},
            mfa_active=True, props={"customStatus": "{}"},
            username="renamed", email="new@example.invalid", nickname="N", first_name="F",
            last_name="L", position="P", locale="de")
        self.assertEqual(verify_accounts(self.client, before), 2)
        self.assertEqual(protected_accounts(self.client.users(), self.users), before)


if __name__ == "__main__":
    unittest.main()
