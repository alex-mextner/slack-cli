"""An already imported post keeps the actor it was imported with.

Slack can re-attribute an old message between two exports. Native import matches an
existing post by time, text and author, so writing it under the new actor would
duplicate it.
"""

import json
import unittest
import zipfile

import test_importer
from slack_cli.archive_input import Archive
from slack_cli.import_bundle import native_post, write_bundle
from slack_cli.import_channels import channel_plans
from slack_cli.import_identity import resolve_identities
from slack_cli.import_target import keep_recorded_authors, verify_source_bindings

GHOST = "BGHOST01"
GHOST_ACCOUNT = {
    "id": "mghost",
    "username": "slack-bghost01",
    "email": "bghost01@slack-import.invalid",
    "delete_at": 1,
}
ROOT = "1700000000.000001"
REPLY = "1700000001.000001"


class ExistingPostActors(unittest.TestCase):
    def setUp(self):
        self.fixture = test_importer.ImportTests("test_inspection_is_self_contained")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.targets = self.fixture.targets() + [GHOST_ACCOUNT]

    def plan(self, source):
        users = resolve_identities(source, self.targets)
        channels = channel_plans(source, users, "glide-vc")
        channels["DONE"]["target_id"] = "channel-done"
        return users, channels

    def imported_root(self, source, users, channels, *, recorded, author):
        """The destination post of the thread root, as an earlier import wrote it."""
        post = native_post(source.messages[("DONE", ROOT)], source, users, channels)
        post.update(id="existing", user_id=author, update_at=1, channel_id="channel-done")
        post["props"]["chatapp_slack_import"]["user_id"] = recorded
        return {(source.workspace, "DONE", ROOT): post}

    def test_changed_source_author_keeps_the_recorded_actor(self):
        with Archive(self.fixture.source) as source:
            users, channels = self.plan(source)
            existing = self.imported_root(
                source, users, channels, recorded=GHOST, author="mghost"
            )
            with self.assertRaisesRegex(ValueError, "source_identity_requires_mapping"):
                verify_source_bindings(source, users, channels, existing)
            changes = keep_recorded_authors(source, users, self.targets, existing)
            verify_source_bindings(source, users, channels, existing)
            self.assertEqual(
                changes,
                [
                    {
                        "channel_id": "DONE",
                        "ts": ROOT,
                        "source_actor": "UONE",
                        "recorded_actor": GHOST,
                    }
                ],
            )
            self.assertEqual(
                users[GHOST],
                {
                    "slack_id": GHOST,
                    "username": "slack-bghost01",
                    "id": "mghost",
                    "email": "bghost01@slack-import.invalid",
                    "new": False,
                    "disabled": True,
                    "kind": "bot",
                },
            )
            self.assertEqual(source.messages[("DONE", ROOT)]["user_id"], GHOST)
            self.assertEqual(source.messages[("DONE", REPLY)]["user_id"], "UTWO")

    def test_a_selected_reply_keeps_the_existing_root_under_its_actor(self):
        with Archive(self.fixture.source) as source:
            users, channels = self.plan(source)
            existing = self.imported_root(
                source, users, channels, recorded=GHOST, author="mghost"
            )
            keep_recorded_authors(source, users, self.targets, existing)
            result = write_bundle(
                source,
                self.fixture.root / "native.zip",
                users,
                existing=existing,
                selected={("DONE", REPLY)},
            )
        with zipfile.ZipFile(result["path"]) as bundle:
            rows = [json.loads(line) for line in bundle.read("import.jsonl").splitlines()]
        root = next(row["direct_post"] for row in rows if row["type"] == "direct_post")
        self.assertEqual(root["user"], "slack-bghost01")
        self.assertEqual([reply["user"] for reply in root["replies"]], ["two"])

    def test_an_actor_already_in_the_archive_is_checked_against_its_own_identity(self):
        with Archive(self.fixture.source) as source:
            users, channels = self.plan(source)
            known = set(users)
            existing = self.imported_root(
                source, users, channels, recorded="UTWO", author="m2"
            )
            changes = keep_recorded_authors(source, users, self.targets, existing)
            verify_source_bindings(source, users, channels, existing)
            self.assertEqual(set(users), known)
            self.assertEqual(changes[0]["recorded_actor"], "UTWO")
            wrong = self.imported_root(
                source, users, channels, recorded="UTWO", author="m1"
            )
            with self.assertRaisesRegex(ValueError, "source_identity_requires_mapping"):
                verify_source_bindings(source, users, channels, wrong)

    def test_a_changed_identity_map_still_requires_mapping(self):
        with Archive(self.fixture.source) as source:
            users, channels = self.plan(source)
            known = set(users)
            existing = self.imported_root(
                source, users, channels, recorded="UONE", author="m2"
            )
            self.assertEqual(keep_recorded_authors(source, users, self.targets, existing), [])
            self.assertEqual(set(users), known)
            with self.assertRaisesRegex(ValueError, "source_identity_requires_mapping"):
                verify_source_bindings(source, users, channels, existing)

    def test_missing_destination_account_for_the_recorded_actor_is_rejected(self):
        with Archive(self.fixture.source) as source:
            users, channels = self.plan(source)
            existing = self.imported_root(
                source, users, channels, recorded=GHOST, author="unknown-account"
            )
            with self.assertRaisesRegex(ValueError, "destination_identity_missing"):
                keep_recorded_authors(source, users, self.targets, existing)


if __name__ == "__main__":
    unittest.main()
