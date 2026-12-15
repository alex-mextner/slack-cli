"""Every supported identity map shape reaches the resolver; malformed ones are rejected cleanly."""
import json
import unittest

import test_importer
from slack_cli.archive_input import Archive
from slack_cli.import_identity import load_mapping, resolve_identities
from slack_cli.migration_common import MigrationError

TARGETS = [
    {"id": "m1", "username": "alice", "email": "alice@example.test", "delete_at": 0},
    {"id": "m2", "username": "bob", "email": "bob@example.test", "delete_at": 0},
]
EXPECTED = {"UONE": "m1", "UTWO": "m2"}


class IdentityMapForms(unittest.TestCase):
    def setUp(self):
        self.fixture = test_importer.ImportTests("test_inspection_is_self_contained")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        # The archive's own emails match nobody, so only the map can bind these authors.
        for row in self.fixture.users:
            row["email"] = row["id"].lower() + "@archive.test"
        self.fixture.write()

    def resolved(self, mapping):
        with Archive(self.fixture.source) as source:
            users = resolve_identities(source, TARGETS, mapping)
        return {uid: user["id"] for uid, user in users.items()}

    def test_every_supported_shape_binds_the_named_accounts(self):
        shapes = {
            "usernames": {"UONE": "alice", "UTWO": "bob"},
            "rows": {"users": {"UONE": {"username": "alice"}, "UTWO": {"username": "bob"}}},
            "listed rows": {"workspace_id": "TTEST01", "owner_slack_id": "UONE", "users": [
                {"slack_id": "UONE", "username": "alice"}, {"slack_id": "UTWO", "username": "bob"}]},
            "top-level list": [{"slack_id": "UONE", "username": "alice"},
                               {"slack_id": "UTWO", "username": "bob"}],
            "earlier list keys": [{"slack_user_id": "UONE", "target_username": "alice"},
                                  {"slack_user_id": "UTWO", "target_username": "bob"}],
        }
        for name, mapping in shapes.items():
            with self.subTest(shape=name):
                self.assertEqual(self.resolved(mapping), EXPECTED)

    def test_a_map_file_is_read_like_the_inline_value(self):
        path = self.fixture.root / "identities.json"
        path.write_text(json.dumps([{"slack_user_id": "UONE", "target_username": "alice"},
                                    {"slack_user_id": "UTWO", "target_username": "bob"}]))
        self.assertEqual(self.resolved(path), EXPECTED)
        self.assertEqual(self.resolved(str(path)), EXPECTED)

    def test_malformed_shapes_are_a_clean_error_not_a_crash(self):
        broken = {
            "row without an ID": [{"username": "alice"}],
            "row that is not an object": ["UONE"],
            "empty ID": [{"slack_id": "", "username": "alice"}],
            "non-text ID": [{"slack_id": 5, "username": "alice"}],
            "the same user twice": [{"slack_id": "UONE", "username": "alice"},
                                    {"slack_id": "UONE", "username": "bob"}],
            "non-text username": {"UONE": {"username": ["alice"]}},
            "non-text target ID": {"UONE": {"username": "alice", "target_existing_user_id": 7}},
            "row that is neither": {"UONE": 5},
            "users that is neither": {"users": "alice"},
            "not a map": 5,
        }
        for name, mapping in broken.items():
            with self.subTest(shape=name):
                with Archive(self.fixture.source) as source:
                    with self.assertRaisesRegex(MigrationError, "invalid_identity_map"):
                        load_mapping(mapping, source)

    def test_an_unreadable_map_file_is_a_clean_error(self):
        path = self.fixture.root / "identities.json"
        path.write_text("{not json")
        with Archive(self.fixture.source) as source:
            with self.assertRaisesRegex(MigrationError, "invalid_identity_map"):
                load_mapping(path, source)

    def test_the_workspace_and_owner_of_a_map_are_still_checked(self):
        with Archive(self.fixture.source) as source:
            with self.assertRaisesRegex(MigrationError, "identity_workspace_mismatch"):
                load_mapping({"workspace_id": "TOTHER", "users": {}}, source)
            with self.assertRaisesRegex(MigrationError, "identity_owner_mismatch"):
                load_mapping({"owner_slack_id": "UOTHER", "users": {}}, source)

    def test_wrapper_fields_are_not_mistaken_for_users(self):
        with Archive(self.fixture.source) as source:
            rows = load_mapping({"workspace_id": "TTEST01", "owner_slack_id": "UONE",
                                 "UTWO": "bob"}, source)
        self.assertEqual(rows, {"UTWO": {"username": "bob"}})


if __name__ == "__main__":
    unittest.main()
