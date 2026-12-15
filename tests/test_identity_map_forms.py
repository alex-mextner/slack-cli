"""Every supported identity map shape reaches the resolver; malformed ones are rejected cleanly."""
import json
import unittest

import test_importer
from slack_cli.archive_input import Archive
from slack_cli.import_identity import load_mapping, resolve_identities
from slack_cli.migration_common import MigrationError
from slack_cli.wizard_jobs import safe_error_details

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


class ExplicitUsernames(unittest.TestCase):
    """A mapped username binds an existing account; it never silently creates one."""

    def setUp(self):
        self.fixture = test_importer.ImportTests("test_inspection_is_self_contained")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)

    def resolve(self, mapping, targets=TARGETS):
        with Archive(self.fixture.source) as source:
            return resolve_identities(source, targets, mapping)

    def test_a_misspelt_username_is_an_error_naming_the_user_and_the_name(self):
        with self.assertRaisesRegex(MigrationError, "identity_username_not_found") as caught:
            self.resolve({"UONE": "alic", "UTWO": "bob"})
        self.assertEqual(caught.exception.details, {"slack_id": "UONE", "username": "alic"})
        self.assertEqual(safe_error_details(caught.exception), caught.exception.details)

    def test_a_row_may_ask_for_a_new_disabled_account(self):
        for key in ("new", "disable_new_account"):
            with self.subTest(key=key):
                users = self.resolve({"UONE": "alice", "UTWO": {"username": "fresh-person", key: True}})
                self.assertEqual(users["UONE"]["id"], "m1")
                self.assertTrue(users["UTWO"]["new"] and users["UTWO"]["disabled"])
                self.assertEqual(users["UTWO"]["username"], "fresh-person")

    def test_the_same_row_binds_the_account_once_it_exists(self):
        created = {"id": "m9", "username": "fresh-person", "email": "fresh@example.test", "delete_at": 5}
        users = self.resolve({"UONE": "alice", "UTWO": {"username": "fresh-person", "new": True}},
                             TARGETS + [created])
        self.assertEqual((users["UTWO"]["id"], users["UTWO"]["new"]), ("m9", False))

    def test_the_permission_to_create_must_be_a_boolean(self):
        for value in ("yes", 1, None):
            with self.subTest(value=value):
                with self.assertRaisesRegex(MigrationError, "invalid_identity_map"):
                    self.resolve({"UONE": {"username": "alice"}, "UTWO": {"username": "x-user", "new": value}})

    def test_a_pinned_account_that_disappeared_keeps_its_own_error(self):
        mapping = {"UONE": {"username": "gone-user", "target_existing_user_id": "m7"}}
        with self.assertRaisesRegex(MigrationError, "identity_target_changed"):
            self.resolve(mapping)


if __name__ == "__main__":
    unittest.main()
