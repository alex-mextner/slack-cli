"""Emoji rendering must preserve source bytes and protected destinations."""

import copy
import hashlib
from types import SimpleNamespace
import unittest

from slack_cli.import_bundle import native_post
from slack_cli import migration_render


class EmojiRenderTests(unittest.TestCase):
    def setUp(self):
        self.custom = "slack_ttest01_party_a1b2c3"
        self.aliases = {
            "party": self.custom,
            "celebrate": self.custom,
            "approve": "thumbsup",
        }
        self.archive = SimpleNamespace(
            workspace="TTEST01",
            sha256="a" * 64,
            files={},
            emoji_aliases=self.aliases,
        )
        self.users = {
            "UONE": {"username": "one", "kind": "human"},
            "UTWO": {"username": "two", "kind": "human"},
        }
        self.channels = {
            "DONE": {"kind": "direct", "members": ["UONE", "UTWO"]}
        }

    def post(self, text, reactions=None, existing=None):
        row = {
            "channel_id": "DONE",
            "ts": "1700000000.000001",
            "user_id": "UONE",
            "text": text,
            "files": [],
            "reactions": reactions or [],
            "_record_sha256": "b" * 64,
        }
        before = copy.deepcopy(row)
        post = native_post(
            row, self.archive, self.users, self.channels, existing=existing
        )
        self.assertEqual(row, before, "Rendering must not rewrite the Slack source")
        metadata = post["props"]["chatapp_slack_import"]
        self.assertEqual(
            metadata["original_text_sha256"],
            hashlib.sha256(text.encode()).hexdigest(),
        )
        self.assertEqual(metadata["record_sha256"], "b" * 64)
        self.assertEqual(
            metadata["rendered_sha256"],
            hashlib.sha256(post["message"].encode()).hexdigest(),
        )
        return post

    def test_visible_custom_and_builtin_aliases_preserve_provenance(self):
        text = "Thanks \u00e9\u00e8 :party: :celebrate: :approve: :unknown:"
        post = self.post(text)
        self.assertEqual(
            post["message"],
            f"Thanks \u00e9\u00e8 :{self.custom}: :{self.custom}: :thumbsup: :unknown:",
        )
        metadata = post["props"]["chatapp_slack_import"]
        self.assertNotEqual(
            metadata["original_text_sha256"], metadata["rendered_sha256"]
        )

    def test_reaction_footer_and_native_reactions_use_same_aliases(self):
        reactions = [
            {"name": "party", "count": 1, "users": ["UONE"]},
            {"name": "approve", "count": 2, "users": ["UONE", "UTWO"]},
        ]
        post = self.post("Done", reactions=reactions)
        self.assertEqual(
            post["message"],
            f"Done\n\n_Reactions from Slack:_ :thumbsup: ×2 · :{self.custom}: ×1",
        )
        self.assertEqual(
            [(item["user"], item["emoji_name"]) for item in post["reactions"]],
            [("one", self.custom), ("one", "thumbsup"), ("two", "thumbsup")],
        )
        self.assertEqual(
            post["props"]["chatapp_slack_import"]["reaction_observations"], reactions
        )

    def test_inline_fenced_code_and_link_destinations_are_unchanged(self):
        protected = (
            "\\:party: `inside :party:`\n"
            "```python\nvalue = ':party:'\n```\n"
            "[link](https://example.test/:party:?q=:approve:) "
            "<https://example.test/:party:>"
        )
        text = ":party: " + protected + " :approve:"
        self.assertEqual(
            migration_render.translate_emoji_tokens(text, self.aliases),
            f":{self.custom}: " + protected + " :thumbsup:",
        )

    def test_visible_markdown_link_labels_change_but_url_does_not(self):
        cases = [
            (
                "[Release :party:](https://example.test/:party:?q=:approve:)",
                f"[Release :{self.custom}:](https://example.test/:party:?q=:approve:)",
            ),
            (
                "[Release :party: `code :approve:`](https://example.test/p_(x)/:party:)",
                f"[Release :{self.custom}: `code :approve:`](https://example.test/p_(x)/:party:)",
            ),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(
                    migration_render.translate_emoji_tokens(text, self.aliases), expected
                )

    def test_replay_records_hash_of_retained_destination_representation(self):
        existing = {
            "message": "Earlier native representation :party:",
            "create_at": 1700000000000,
            "props": {"existing_property": "preserved"},
        }
        post = self.post("Source :party:", existing=existing)
        self.assertEqual(post["message"], existing["message"])
        self.assertEqual(post["create_at"], existing["create_at"])
        self.assertEqual(post["props"]["existing_property"], "preserved")


if __name__ == "__main__":
    unittest.main()
