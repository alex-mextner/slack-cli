import unittest

OWNER = "UOWNER01"
from slack_cli.migration_render import translate, reaction_footer, file_footer
from slack_cli.migration_common import timestamp


class RenderTests(unittest.TestCase):
    def test_slack_skin_tone_footer_maps_to_native_name(self):
        value = reaction_footer([{"name": "thumbsup::skin-tone-6", "count": 1}])
        self.assertIn(":thumbsup_dark_skin_tone: ×1", value)

    def test_timestamp_precision_never_uses_float(self):
        self.assertEqual(
            timestamp("1796388368.942999"), (1796388368942999, 1796388368942)
        )

    def test_mrkdwn_and_existing_markdown_do_not_change_code_or_link_targets(self):
        text = "*bold `inline *literal*`* and ~old~ <https://example.invalid/a_(b)?x=1&amp;y=2|label>"
        out = translate(text, {}, {})
        self.assertIn("**bold `inline *literal*`**", out)
        self.assertIn("~~old~~", out)
        self.assertIn("[label](https://example.invalid/a_%28b%29?x=1&y=2)", out)
        self.assertEqual(
            translate("```\n*literal* <https://a.invalid>\n```", {}, {}),
            "```\n*literal* <https://a.invalid>\n```",
        )
        self.assertEqual(
            translate("**already bold** [link](https://a.invalid/x_y)", {}, {}),
            "**already bold** [link](https://a.invalid/x_y)",
        )

    def test_reaction_counts_are_observations_and_file_footer_is_status_free(self):
        self.assertIn(
            "×2 / ×3",
            reaction_footer(
                [{"name": "tada", "count": 3}, {"name": "tada", "count": 2}]
            ),
        )
        self.assertNotIn(
            "unavailable", file_footer([{"id": "FFILE001", "name": "demo.txt"}])
        )

    def test_balanced_and_escaped_markdown_destinations_remain_byte_identical(self):
        for text in (
            r"[link](https://example.invalid/a(b)*c*)",
            r"[link](https://example.invalid/(foo)*bar*)",
            r"[link](https://example.invalid/a\)b)",
            "[label `code`](https://example.invalid/a(b))",
        ):
            self.assertEqual(translate(text, {}, {}), text)

    def test_private_labels_are_removed_after_malformed_or_native_links(self):
        from slack_cli.import_bundle import native_post
        from slack_cli.migration_common import canonical
        from types import SimpleNamespace

        channels = {
            "CPRIVATE1": {"kind": "channel", "type": "P"},
            "COPEN001": {
                "kind": "channel",
                "type": "O",
                "name": "general",
                "team": "glide-vc",
            },
        }
        examples = [
            "[First paragraph\\n\\n<#CPRIVATE1|confidential-acquisition>\\n\\n](https://example.invalid)",
            "[x](\\\\\\n<#CPRIVATE1|confidential-acquisition>)",
            "[<#CPRIVATE1|confidential-acquisition>](https://example.invalid)",
        ]
        users = {OWNER: {"username": "owner"}}
        source = SimpleNamespace(workspace="TEXAMPLE1", sha256="0" * 64, files={})
        for example in examples:
            with self.subTest(text=example):
                row = {
                    "channel_id": "COPEN001",
                    "ts": "1700000000.000001",
                    "user_id": OWNER,
                    "text": example,
                    "_record_sha256": "1" * 64,
                }
                post = native_post(row, source, users, channels)
                self.assertNotIn("confidential-acquisition", canonical(post))
                self.assertIn("private Slack channel", canonical(post))

    def test_slack_links_are_parsed_before_internal_markup(self):
        examples = {
            "<https://example.invalid|Release `v1.2`>": "[Release `v1.2`](https://example.invalid)",
            "<https://example.invalid|[label](raw)>": r"[\[label\](raw)](https://example.invalid)",
            "<https://example.invalid/?q=[term](raw)|search>": "[search](https://example.invalid/?q=%5Bterm%5D%28raw%29)",
        }
        for source, expected in examples.items():
            with self.subTest(source=source):
                self.assertEqual(translate(source, {}, {}), expected)

    def test_failed_link_does_not_disable_later_code_or_links(self):
        examples = [
            "[broken](url `*literal* ~code~`",
            "[broken](url [valid](https://example.invalid/*path*)",
            '[link](https://example.invalid/*v1* "function(")',
            "[link](https://example.invalid/*v1* 'function)')",
            "[link](<https://example.invalid/*v1*>)",
        ]
        for source in examples:
            with self.subTest(source=source):
                self.assertEqual(translate(source, {}, {}), source)
