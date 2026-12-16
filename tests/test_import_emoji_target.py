"""Destination emoji plans must preserve existing global images and exact bytes."""
from __future__ import annotations

import copy
import hashlib
from types import SimpleNamespace
import unittest

from slack_cli import import_emoji_target
from slack_cli.migration_common import MigrationError


def asset(name="company", data=b"verified-source-image"):
    return {"name": name, "path": "emoji/" + name + "/image.png",
            "data": data, "sha256": hashlib.sha256(data).hexdigest()}


def archive(workspace="TWORKSPACE", images=None):
    return SimpleNamespace(workspace=workspace, emoji_assets=images or [asset()],
                           emoji_aliases={"builtin_alias": "+1"})


class ReadOnlyEmojiClient:
    def __init__(self):
        self.rows, self.images, self.calls = {}, {}, []
        self.lookup_error = None

    def request(self, method, path, data=None):
        self.calls.append((method, path))
        if method != "GET":
            raise AssertionError("Emoji preparation and verification must never write")
        if self.lookup_error:
            raise self.lookup_error
        name = path.removeprefix("/emoji/name/")
        if name not in self.rows:
            raise MigrationError("mattermost_api_error", status=404)
        return copy.deepcopy(self.rows[name])

    def binary_digest(self, path, expected_size):
        self.calls.append(("BINARY_GET", path))
        data = self.images[path]
        if len(data) != expected_size:
            raise MigrationError("destination_attachment_size_mismatch")
        return hashlib.sha256(data).hexdigest()

    def put_fixture(self, name, data):
        identifier = hashlib.sha256(name.encode()).hexdigest()[:26]
        self.rows[name] = {"id": identifier, "name": name, "delete_at": 0}
        self.images["/emoji/" + identifier + "/image"] = data


class DestinationEmojiTests(unittest.TestCase):
    def test_all_custom_images_and_aliases_use_stable_distinct_names(self):
        source = archive(images=[asset(), asset("company_alias")])
        client = ReadOnlyEmojiClient()
        plan = import_emoji_target.prepare_emoji(client, source)
        self.assertEqual(plan["missing_count"], 2)
        self.assertEqual(plan["source_count"], 2)
        self.assertEqual(plan["reused_count"], 0)
        names = [item["name"] for item in source.target_emoji_assets]
        self.assertEqual(len(set(names)), 2)
        self.assertTrue(all(name.startswith("slack_") and len(name) <= 64 for name in names))
        self.assertNotIn("company", names)
        self.assertNotIn("company_alias", names)
        self.assertEqual(source.emoji_aliases["builtin_alias"], "+1")
        self.assertEqual(plan["mapping"]["company"], source.emoji_aliases["company"])
        second = archive(images=[asset(), asset("company_alias")])
        repeated = import_emoji_target.prepare_emoji(ReadOnlyEmojiClient(), second)
        self.assertEqual(repeated["mapping"], plan["mapping"])

    def test_name_binds_workspace_source_name_and_complete_source_digest(self):
        first = import_emoji_target.prepare_emoji(ReadOnlyEmojiClient(), archive())
        foreign = import_emoji_target.prepare_emoji(ReadOnlyEmojiClient(), archive("TOTHER"))
        changed = import_emoji_target.prepare_emoji(
            ReadOnlyEmojiClient(), archive(images=[asset(data=b"different-source")]))
        long_names = [asset("x" * 63 + tail) for tail in ("a", "b")]
        extended = import_emoji_target.prepare_emoji(
            ReadOnlyEmojiClient(), archive(images=long_names))
        self.assertNotEqual(first["mapping"]["company"], foreign["mapping"]["company"])
        self.assertNotEqual(first["mapping"]["company"], changed["mapping"]["company"])
        generated = [extended["mapping"][item["name"]] for item in long_names]
        self.assertEqual(len(set(generated)), 2)
        self.assertTrue(all(len(name) <= 64 for name in generated))

    def test_original_global_name_is_never_read_or_overwritten(self):
        client = ReadOnlyEmojiClient()
        client.put_fixture("company", b"existing-mattermost-brand")
        source = archive()
        import_emoji_target.prepare_emoji(client, source)
        self.assertNotIn(("GET", "/emoji/name/company"), client.calls)
        self.assertEqual(client.images["/emoji/" + client.rows["company"]["id"] + "/image"],
                         b"existing-mattermost-brand")
        self.assertTrue(all(method == "GET" for method, _ in client.calls))

    def test_exact_existing_image_is_reused_and_not_added_to_native_writes(self):
        client, source = ReadOnlyEmojiClient(), archive()
        initial = import_emoji_target.prepare_emoji(client, source)
        name = initial["mapping"]["company"]
        client.put_fixture(name, source.emoji_assets[0]["data"])
        plan = import_emoji_target.prepare_emoji(client, source)
        self.assertEqual(plan["missing_count"], 0)
        self.assertEqual(plan["reused_count"], 1)
        self.assertEqual(source.target_emoji_assets, [])
        self.assertEqual(len(source.expected_emoji_assets), 1)
        self.assertTrue(all(method in ("GET", "BINARY_GET") for method, _ in client.calls))

    def test_existing_generated_name_with_different_image_is_preflight_conflict(self):
        client, probe = ReadOnlyEmojiClient(), archive()
        plan = import_emoji_target.prepare_emoji(client, probe)
        client.put_fixture(plan["mapping"]["company"], b"x" * len(probe.emoji_assets[0]["data"]))
        source = archive()
        with self.assertRaisesRegex(MigrationError, "destination_emoji_conflict"):
            import_emoji_target.prepare_emoji(client, source)
        self.assertFalse(hasattr(source, "target_emoji_assets"))
        self.assertTrue(all(method in ("GET", "BINARY_GET") for method, _ in client.calls))

    def test_existing_generated_name_with_wrong_size_is_conflict(self):
        client, source = ReadOnlyEmojiClient(), archive()
        plan = import_emoji_target.prepare_emoji(client, source)
        client.put_fixture(plan["mapping"]["company"], b"short")
        with self.assertRaisesRegex(MigrationError, "destination_emoji_conflict"):
            import_emoji_target.prepare_emoji(client, source)

    def test_lookup_permission_or_server_error_is_never_treated_as_absence(self):
        for status in (401, 403, 500):
            with self.subTest(status=status):
                client = ReadOnlyEmojiClient()
                client.lookup_error = MigrationError("mattermost_api_error", status=status)
                with self.assertRaises(MigrationError) as error:
                    import_emoji_target.prepare_emoji(client, archive())
                self.assertEqual(error.exception.details["status"], status)

    def test_modified_cached_source_image_fails_before_any_destination_read(self):
        item = asset()
        item["data"] = b"changed after source verification"
        client = ReadOnlyEmojiClient()
        with self.assertRaisesRegex(MigrationError, "emoji_digest_mismatch"):
            import_emoji_target.prepare_emoji(client, archive(images=[item]))
        self.assertEqual(client.calls, [])

    def test_readback_verifies_every_materialized_custom_alias(self):
        client, source = ReadOnlyEmojiClient(), archive(images=[asset(), asset("company_alias")])
        import_emoji_target.prepare_emoji(client, source)
        for item in source.expected_emoji_assets:
            client.put_fixture(item["name"], item["data"])
        result = import_emoji_target.verify_emoji(client, source)
        self.assertEqual(result["custom_emoji"], 2)
        self.assertEqual(result["emoji_images_hashed"], 2)
        self.assertEqual(result["emoji_bytes"], sum(len(item["data"]) for item in source.emoji_assets))

    def test_missing_readback_image_does_not_report_success(self):
        client, source = ReadOnlyEmojiClient(), archive()
        import_emoji_target.prepare_emoji(client, source)
        with self.assertRaisesRegex(MigrationError, "destination_emoji_missing"):
            import_emoji_target.verify_emoji(client, source)

    def test_changed_readback_image_does_not_report_success(self):
        client, source = ReadOnlyEmojiClient(), archive()
        plan = import_emoji_target.prepare_emoji(client, source)
        client.put_fixture(plan["mapping"]["company"], b"x" * len(source.emoji_assets[0]["data"]))
        with self.assertRaisesRegex(MigrationError, "destination_emoji_image_mismatch"):
            import_emoji_target.verify_emoji(client, source)

    def test_readback_name_must_equal_requested_name(self):
        client, source = ReadOnlyEmojiClient(), archive()
        plan = import_emoji_target.prepare_emoji(client, source)
        name = plan["mapping"]["company"]
        client.put_fixture(name, source.emoji_assets[0]["data"])
        client.rows[name]["name"] = "unrelated"
        with self.assertRaisesRegex(MigrationError, "destination_emoji_identity_mismatch"):
            import_emoji_target.verify_emoji(client, source)

    def test_empty_catalog_has_no_reads_and_no_native_work(self):
        source = archive()
        source.emoji_assets = []
        source.emoji_aliases = {}
        client = ReadOnlyEmojiClient()
        plan = import_emoji_target.prepare_emoji(client, source)
        self.assertEqual(plan["missing_count"], 0)
        self.assertEqual(plan["source_count"], 0)
        self.assertEqual(import_emoji_target.verify_emoji(client, source)["custom_emoji"], 0)
        self.assertEqual(client.calls, [])


if __name__ == "__main__":
    unittest.main()
