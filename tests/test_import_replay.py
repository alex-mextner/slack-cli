"""Regression coverage for identity reuse, replay and stale upload state."""

import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock
import zipfile
from PIL import Image
import test_importer
from slack_cli.archive_input import Archive
from slack_cli.import_bundle import write_bundle, native_post
from slack_cli.import_channels import channel_plans
from slack_cli.import_identity import resolve_identities
from slack_cli.import_emoji_target import _target_name
from slack_cli.import_updates import plan_updates
from slack_cli.mm_api import Mattermost


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_importer.ImportTests("test_inspection_is_self_contained")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)

    def test_legacy_checkpoint_tree_has_a_bounded_public_status(self):
        from slack_cli.archive_input import inspect_archive

        f = self.fixture
        f.manifest["format_version"] = 1
        f.manifest["export_state"] = {
            "threads": {"T" + str(i): {"cursor": "x" * 500} for i in range(3000)}
        }
        f.write()
        summary = inspect_archive(f.source)
        self.assertEqual(summary["export_state"], "legacy_text_only")
        self.assertLess(len(json.dumps(summary)), 2048)

    def test_same_size_changed_upload_cannot_resume(self):
        f = self.fixture
        path = f.root / "native.zip"
        path.write_bytes(b"new")
        checkpoint = f.root / "upload.json"
        old = {
            "origin": "https://mattermost.example",
            "operator_id": "owner",
            "sha256": hashlib.sha256(b"old").hexdigest(),
            "bytes": 3,
            "filename": path.name,
        }
        checkpoint.write_text(json.dumps({"id": "upload", "binding": old}))
        client = Mattermost("https://mattermost.example", "synthetic")
        client.request = Mock(side_effect=AssertionError("network must not be called"))
        with self.assertRaisesRegex(ValueError, "upload_checkpoint_mismatch"):
            client.upload(path, checkpoint, binding={"operator_id": "owner"})
        client.request.assert_not_called()

    def test_upload_cannot_cross_origin_or_operator(self):
        f = self.fixture
        path = f.root / "native.zip"
        path.write_bytes(b"old")
        checkpoint = f.root / "upload.json"
        old = {
            "origin": "https://first.example",
            "operator_id": "owner",
            "sha256": hashlib.sha256(b"old").hexdigest(),
            "bytes": 3,
            "filename": path.name,
        }
        checkpoint.write_text(json.dumps({"id": "upload", "binding": old}))
        for origin, owner in [
            ("https://second.example", "owner"),
            ("https://first.example", "other"),
        ]:
            with self.subTest(origin=origin, owner=owner):
                client = Mattermost(origin, "synthetic")
                client.request = Mock(
                    side_effect=AssertionError("network must not be called")
                )
                with self.assertRaisesRegex(ValueError, "upload_checkpoint_mismatch"):
                    client.upload(path, checkpoint, binding={"operator_id": owner})

    def test_server_session_owner_must_match_current_operator(self):
        f = self.fixture
        path = f.root / "native.zip"
        path.write_bytes(b"old")
        client = Mattermost("https://first.example", "synthetic")
        client.request = Mock(
            return_value={
                "id": "upload",
                "filename": path.name,
                "file_size": 3,
                "file_offset": 0,
                "user_id": "other",
            }
        )
        with self.assertRaisesRegex(ValueError, "upload_session_owner_mismatch"):
            client.upload(
                path, f.root / "upload.json", binding={"operator_id": "owner"}
            )
        self.assertEqual(client.request.call_count, 1)

    def test_legacy_expanded_mention_is_representation_equivalent(self):
        f = self.fixture
        f.messages[0]["text"] = "<@UTWO|Member label>"
        f.write()
        with Archive(f.source) as source:
            users = resolve_identities(source, f.targets())
            channels = channel_plans(source, users, "glide-vc")
            post = native_post(
                next(iter(source.messages.values())), source, users, channels
            )
        post.update(id="existing", user_id="m1", update_at=1)
        post["props"]["chatapp_slack_import"]["version"] = 1
        post["props"]["chatapp_slack_import"].pop("rendered_sha256")
        f.messages[0]["text"] = "<@UTWO>"
        f.write()
        with Archive(f.source) as source:
            users = resolve_identities(source, f.targets())
            channels = channel_plans(source, users, "glide-vc")
            updates, conflicts, equivalent = plan_updates(
                source,
                users,
                channels,
                {(source.workspace, "DONE", f.messages[0]["ts"]): post},
            )
        self.assertEqual(updates, [])
        self.assertEqual(conflicts, [])
        self.assertEqual(equivalent, [("DONE", f.messages[0]["ts"])])

    def test_destination_edit_becomes_conflict_and_is_preserved(self):
        f = self.fixture
        with Archive(f.source) as source:
            users = resolve_identities(source, f.targets())
            channels = channel_plans(source, users, "glide-vc")
            post = native_post(
                next(iter(source.messages.values())), source, users, channels
            )
        post.update(
            id="existing", user_id="m1", update_at=1, message="destination user edit"
        )
        f.messages[0]["text"] = "Slack was edited too"
        f.write()
        with Archive(f.source) as source:
            updates, conflicts, equivalent = plan_updates(
                source,
                users,
                channels,
                {(source.workspace, "DONE", f.messages[0]["ts"]): post},
            )
            self.assertTrue(
                source.messages[("DONE", f.messages[0]["ts"])]["_deferred_update"]
            )
        self.assertEqual(updates, [])
        self.assertEqual(conflicts[0]["reason"], "destination_post_edited")

    def test_historical_actor_reuses_verified_disabled_account(self):
        f = self.fixture
        f.users.append(
            {"id": "BACTOR01", "kind": "bot", "email": "different@example.test"}
        )
        f.messages[0]["reactions"] = [
            {"name": "thumbsup", "count": 1, "users": ["BACTOR01"]}
        ]
        f.write()
        target = {
            "id": "mbot",
            "username": "slack-bactor01",
            "email": "bactor01@slack-import.invalid",
            "delete_at": 1,
        }
        with Archive(f.source) as source:
            identities = resolve_identities(source, f.targets() + [target])
        self.assertFalse(identities["BACTOR01"]["new"])
        self.assertEqual(identities["BACTOR01"]["id"], "mbot")

    def test_nine_member_group_has_exact_private_channel_fallback(self):
        f = self.fixture
        members = ["UONE", "UTWO"] + ["UEXTRA" + str(index) for index in range(7)]
        f.conversations[0].update(type="Group Direct Message", members=members)
        f.users.extend({"id": uid, "kind": "human"} for uid in members[2:])
        f.write()
        with Archive(f.source) as source:
            identities = resolve_identities(source, f.targets())
            plans = channel_plans(source, identities, "glide-vc")
        plan = plans["DONE"]
        self.assertTrue(plan["fallback_from_group_dm"])
        self.assertEqual(plan["type"], "P")
        self.assertEqual(set(plan["members"]), set(members))

    def test_custom_emoji_and_alias_are_native_assets(self):
        f = self.fixture
        picture = io.BytesIO()
        Image.new("RGBA", (2, 2), "blue").save(picture, format="PNG")
        data = picture.getvalue()
        emoji = {
            "schema_version": 1,
            "emoji": [
                {
                    "name": "custom",
                    "available": True,
                    "path": "slack-archive/emoji/custom.png",
                    "bytes": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                },
                {"name": "custom_alias", "available": True, "alias": "custom"},
            ],
        }
        with zipfile.ZipFile(f.source, "a") as archive:
            archive.writestr("slack-archive/emoji.json", json.dumps(emoji))
            archive.writestr("slack-archive/emoji/custom.png", data)
        with Archive(f.source) as source:
            result = write_bundle(
                source, f.root / "native.zip", resolve_identities(source, f.targets())
            )
        with zipfile.ZipFile(result["path"]) as archive:
            records = [
                json.loads(line) for line in archive.read("import.jsonl").splitlines()
            ]
            records = [row["emoji"] for row in records if row["type"] == "emoji"]
            digest = hashlib.sha256(data).hexdigest()
            self.assertEqual(
                {row["name"] for row in records},
                {_target_name("TTEST01", {"name": name, "sha256": digest})
                 for name in ("custom", "custom_alias")},
            )
            for row in records:
                self.assertEqual(archive.read("data/" + row["image"]), data)

    def test_partial_reactions_preserve_known_actors(self):
        f = self.fixture
        f.messages[0]["reactions"] = [
            {
                "name": "thumbsup",
                "count": 2,
                "users": ["UTWO"],
                "actors_complete": False,
            }
        ]
        f.write()
        with Archive(f.source) as source:
            users = resolve_identities(source, f.targets())
            post = native_post(
                next(iter(source.messages.values())),
                source,
                users,
                channel_plans(source, users, "glide-vc"),
            )
        self.assertEqual(
            post["reactions"],
            [{"user": "two", "create_at": 1700000000000, "emoji_name": "thumbsup"}],
        )
        self.assertEqual(
            post["props"]["chatapp_slack_import"]["reaction_observations"][0]["count"],
            2,
        )

    def test_native_millisecond_collision_is_reported(self):
        f = self.fixture
        f.messages[1].update(
            ts="1700000000.000002", text="hello", thread_ts=None, is_thread_reply=False
        )
        f.write()
        with Archive(f.source) as source:
            with self.assertRaisesRegex(
                ValueError, "native_timestamp_identity_collision"
            ):
                write_bundle(
                    source,
                    f.root / "native.zip",
                    resolve_identities(source, f.targets()),
                )


if __name__ == "__main__":
    unittest.main()
