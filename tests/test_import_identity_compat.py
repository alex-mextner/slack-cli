"""Historical identity reuse must be scoped or supported by source provenance."""
from __future__ import annotations

from types import SimpleNamespace
import unittest

from slack_cli import import_identity

WORKSPACE = "TFIRST"
SOURCE = "UHISTORY"
TARGET = "historical-target"


def archive(workspace=WORKSPACE):
    return SimpleNamespace(
        workspace=workspace, owner="UOWNER",
        conversations={"DONE": {"id": "DONE", "type": "Direct Message",
                                 "members": ["UOWNER", SOURCE], "user_id": SOURCE}},
        users={"UOWNER": {"id": "UOWNER", "email": "owner@example.invalid"},
               SOURCE: {"id": SOURCE, "kind": "human"}},
        messages={("DONE", "1700000000.000001"): {
            "user_id": SOURCE, "text": "synthetic", "reactions": [],
        }},
    )


def targets(email):
    return [{"id": "owner-target", "username": "owner", "email": "owner@example.invalid",
             "delete_at": 0},
            {"id": TARGET, "username": "slack-uhistory", "email": email,
             "delete_at": 1}]


def provenance(source_id=SOURCE, target_id=TARGET):
    return {(WORKSPACE, "DONE", "1700000000.000001"): {
        "user_id": target_id,
        "props": {"chatapp_slack_import": {"workspace_id": WORKSPACE, "user_id": source_id}},
    }}


class HistoricalIdentityCompatibility(unittest.TestCase):
    def test_foreign_workspace_scoped_account_is_not_reused(self):
        users = import_identity.resolve_identities(
            archive(), targets("uhistory.tother@slack-import.invalid"))
        historical = users[SOURCE]
        self.assertTrue(historical["new"])
        self.assertTrue(historical["disabled"])
        self.assertIsNone(historical["id"])
        self.assertNotEqual(historical["username"], "slack-uhistory")
        self.assertEqual(historical["email"], "uhistory.tfirst@slack-import.invalid")

    def test_matching_workspace_scoped_account_is_reused(self):
        users = import_identity.resolve_identities(
            archive(), targets("uhistory.tfirst@slack-import.invalid"))
        self.assertEqual(users[SOURCE]["id"], TARGET)
        self.assertFalse(users[SOURCE]["new"])
        self.assertFalse(users[SOURCE].get("needs_workspace_proof"))

    def test_unscoped_legacy_account_requires_workspace_proof(self):
        users = import_identity.resolve_identities(
            archive(), targets("uhistory@slack-import.invalid"))
        self.assertTrue(users[SOURCE].get("needs_workspace_proof"))
        with self.assertRaisesRegex(ValueError, "historical_identity_requires_mapping"):
            import_identity.verify_historical_workspaces(users, {})

    def test_legacy_provenance_matches_both_slack_actor_and_target_id(self):
        users = import_identity.resolve_identities(
            archive(), targets("uhistory@slack-import.invalid"))
        import_identity.verify_historical_workspaces(users, provenance())
        for wrong in (provenance(source_id="UOTHER"), provenance(target_id="different-target")):
            with self.subTest(wrong=bool(wrong)):
                with self.assertRaisesRegex(ValueError, "historical_identity_requires_mapping"):
                    import_identity.verify_historical_workspaces(users, wrong)

    def test_explicit_legacy_map_remains_valid_with_exact_current_target(self):
        mapping = {"workspace_id": WORKSPACE, "owner_slack_id": "UOWNER",
                   "users": [{"slack_id": SOURCE, "username": "slack-uhistory",
                              "target_existing_user_id": TARGET}]}
        users = import_identity.resolve_identities(
            archive(), targets("uhistory@slack-import.invalid"), mapping)
        self.assertEqual(users[SOURCE]["id"], TARGET)
        self.assertFalse(users[SOURCE].get("needs_workspace_proof"))
        import_identity.verify_historical_workspaces(users, {})

    def test_explicit_map_refuses_changed_target_identity(self):
        mapping = {"workspace_id": WORKSPACE, "owner_slack_id": "UOWNER",
                   "users": [{"slack_id": SOURCE, "username": "slack-uhistory",
                              "target_existing_user_id": "previous-target"}]}
        with self.assertRaisesRegex(ValueError, "identity_target_changed"):
            import_identity.resolve_identities(
                archive(), targets("uhistory@slack-import.invalid"), mapping)


if __name__ == "__main__":
    unittest.main()
