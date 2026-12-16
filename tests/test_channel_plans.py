"""Conversation planning must retain distinct private destinations."""
from __future__ import annotations

from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from slack_cli.import_channels import channel_plans
from slack_cli.importer import ImportSession
from slack_cli.migration_common import MigrationError


class ChannelPlanBoundaries(unittest.TestCase):
    def setUp(self):
        self.users = {f"U{number:08}": {"username": f"member-{number}"} for number in range(9)}
        self.members = list(self.users)
        self.owner = self.members[0]

    def source(self, *channels):
        return SimpleNamespace(owner=self.owner, workspace="TEXAMPLE1",
                               conversations={row["id"]: row for row in channels},
                               verify_assets=Mock(return_value=[]))

    def group(self, *, count=9, **changes):
        return {"id": "GAAA0001", "type": "Group Direct Message",
                "name": "Source group", "members": self.members[:count], **changes}

    def regular(self, *, cid="CAAA0001", kind="Public Channel", **changes):
        return {"id": cid, "type": kind, "name": "slack-group-gaaa0001",
                "members": self.members[:2], **changes}

    def test_fallback_name_is_reserved_in_both_source_orders(self):
        for regular in (self.regular(), self.regular(cid="GZZZ0001", kind="Private Channel")):
            with self.subTest(channel=regular["id"]):
                source = self.source(self.group(), regular)
                with self.assertRaises(MigrationError) as caught:
                    channel_plans(source, self.users, "glide-vc")
                self.assertEqual(caught.exception.code, "channel_name_collision")
                self.assertEqual(caught.exception.details["channel_ids"],
                                 sorted([regular["id"], "GAAA0001"]))
                self.assertEqual(caught.exception.details["destination_name"],
                                 "slack-group-gaaa0001")

    def test_explicit_channel_mapping_also_respects_fallback_name(self):
        regular = self.regular(name="a-different-source-name")
        source = self.source(self.group(), regular)
        mapping = {regular["id"]: {"name": "slack-group-gaaa0001"}}
        with self.assertRaisesRegex(MigrationError, "channel_name_collision"):
            channel_plans(source, self.users, "glide-vc", mapping)

    def test_valid_large_group_keeps_private_members_and_stable_name(self):
        source = self.source(self.group(), self.regular(name="public-channel"))
        plans = channel_plans(source, self.users, "glide-vc")
        group = plans["GAAA0001"]
        self.assertEqual(group["type"], "P")
        self.assertEqual(group["name"], "slack-group-gaaa0001")
        self.assertEqual(group["members"], sorted(self.members))
        self.assertEqual(len({plan["name"] for plan in plans.values()}), 2)

    def test_unavailable_membership_is_rejected_for_private_conversations(self):
        rows = (self.regular(kind="Private Channel"),
                self.group(count=3), self.group(count=9))
        for row in rows:
            row["membership_status"] = "unavailable"
            with self.subTest(kind=row["type"], count=len(row["members"])):
                with self.assertRaises(MigrationError) as caught:
                    channel_plans(self.source(row), self.users, "glide-vc")
                self.assertEqual(caught.exception.code, "source_membership_unavailable")
                self.assertEqual(caught.exception.details["channel_id"], row["id"])

    def test_legacy_records_without_explicit_membership_failure_remain_valid(self):
        channel = self.regular(kind="Private Channel", name="legacy-private")
        plan = channel_plans(self.source(channel), self.users, "glide-vc")[channel["id"]]
        self.assertEqual(plan["members"], self.members[:2])
        self.assertEqual(plan["type"], "P")

    def test_collision_stops_preflight_before_any_destination_binding(self):
        source = self.source(self.group(), self.regular())
        client = Mock()
        client.users.return_value = []
        with patch("slack_cli.importer.prepare_emoji", return_value={}), \
             patch("slack_cli.importer.resolve_identities", return_value=self.users), \
             patch("slack_cli.importer.destination_team", return_value={"id": "target-team"}), \
             patch("slack_cli.importer.bind_channels",
                   side_effect=AssertionError("invalid plan reached destination binding")) as bind:
            with self.assertRaisesRegex(MigrationError, "channel_name_collision"):
                ImportSession(source, client, "glide-vc", None, None)
        bind.assert_not_called()
        client.request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
