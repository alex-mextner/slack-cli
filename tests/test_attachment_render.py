"""Bot attachments and block-kit blocks reach the imported post text.

Archive format 2 keeps only Slack's own `text` in a message's `text` field and
leaves bot output in `slack_raw`. Posts imported from the earlier flattened
text export already carry that output as `Attachment:` lines, so the rendering
must reproduce that shape and must not touch messages that render fine today.
"""

import copy
import hashlib
import re
from types import SimpleNamespace
import unittest

import test_importer
from slack_cli.archive_input import Archive
from slack_cli.import_bundle import native_post
from slack_cli.import_channels import channel_plans
from slack_cli.import_identity import resolve_identities
from slack_cli.import_updates import plan_updates
from slack_cli.migration_common import NATIVE_POST_LIMIT
from slack_cli.migration_render import render_history

USERS = {"UONE": {"username": "one"}, "UTWO": {"username": "two"}}
PLACEHOLDER = "[Empty message in Slack archive]"
NOTICE = re.compile(
    r"\n\n_\[Truncated to fit the Mattermost post size limit: (\d+) "
    r"characters of Slack content omitted\.\]_"
)

GITHUB = {
    "id": 1,
    "color": "36a64f",
    "ts": 1700000000,
    "footer_icon": "https://example.test/icon.png",
    "fallback": "[example/repo] Pull request opened by octo",
    "pretext": "[example/repo] Pull request opened by <https://github.test/octo|octo>",
    "title": "#12 Render attachments",
    "title_link": "https://github.test/example/repo/pull/12",
    "text": "First line\nSecond line",
    "footer": "<https://github.test/example/repo|example/repo>",
}
FIGMA = {
    "id": 1,
    "fallback": "New comment",
    "title": "Design system",
    "title_link": "https://figma.test/file/ABC?node-id=1%3A2",
    "text": "*Alex* said: ship it &amp; _celebrate_",
    "fields": [
        {"title": "Status", "value": "Open", "short": True},
        {"title": "", "value": "Unlabelled value"},
        {"title": "Orphan title", "value": ""},
    ],
    "footer": "Figma",
}
LINK_PREVIEW = {
    "id": 1,
    "from_url": "https://example.test/a",
    "original_url": "https://example.test/a",
    "service_name": "Example",
    "title": "Preview title",
    "title_link": "https://example.test/a",
    "text": "Preview text",
}


def row(text="", raw=None, **extra):
    value = {
        "channel_id": "DONE",
        "ts": "1700000000.000001",
        "user_id": "UONE",
        "text": text,
        "files": [],
        "reactions": [],
    }
    if raw is not None:
        value["slack_raw"] = raw
    value.update(extra)
    return value


def render(*args, **kwargs):
    return render_history(row(*args, **kwargs), USERS, {})[0]


class AttachmentRenderTests(unittest.TestCase):
    def test_github_attachment_becomes_the_empty_post_body(self):
        self.assertEqual(
            render("", {"attachments": [GITHUB]}),
            "\nAttachment: [example/repo] Pull request opened by "
            "[octo](https://github.test/octo)\n"
            "#12 Render attachments (https://github.test/example/repo/pull/12)\n"
            "First line\nSecond line\n"
            "[example/repo](https://github.test/example/repo)",
        )

    def test_figma_attachment_follows_message_text_and_keeps_markup(self):
        self.assertEqual(
            render("Alex commented", {"attachments": [FIGMA]}),
            "Alex commented\nAttachment: Design system "
            "(https://figma.test/file/ABC?node-id=1%3A2)\n"
            "**Alex** said: ship it & _celebrate_\n"
            "Status: Open\nUnlabelled value\nOrphan title\nFigma",
        )

    def test_each_attachment_is_its_own_block_with_mentions_resolved(self):
        attachments = [
            {
                "id": 1,
                "pretext": "<@UONE> posted an update",
                "fields": [
                    {"title": "Done", "value": "Shipped the importer", "short": False},
                    {"title": "Next", "value": "Review", "short": False},
                ],
                "footer": "Steady",
            },
            {"id": 2, "title": "Blockers", "text": "None"},
        ]
        self.assertEqual(
            render("", {"attachments": attachments}),
            "\nAttachment: @one posted an update\nDone: Shipped the importer\n"
            "Next: Review\nSteady\nAttachment: Blockers\nNone",
        )

    def test_fallback_is_only_used_when_nothing_else_is_shown(self):
        self.assertNotIn(GITHUB["fallback"], render("", {"attachments": [GITHUB]}))
        self.assertEqual(
            render("", {"attachments": [{"id": 1, "fallback": "Plain fallback"}]}),
            "\nAttachment: Plain fallback",
        )

    def test_attachment_blocks_render_as_lines(self):
        blocks = [
            {"type": "section", "text": {"type": "mrkdwn", "text": "*Issue* moved"}},
            {"type": "divider"},
            {
                "type": "context",
                "elements": [
                    {"type": "mrkdwn", "text": "Linear"},
                    {"type": "mrkdwn", "text": "<https://linear.test/ABC-1|ABC-1>"},
                ],
            },
            {
                "type": "actions",
                "elements": [
                    {"type": "button", "text": {"type": "plain_text", "text": "Open"}},
                    {"type": "static_select", "placeholder": {"text": "Pick"}},
                ],
            },
        ]
        self.assertEqual(
            render("", {"attachments": [{"id": 1, "blocks": blocks}]}),
            "\nAttachment: **Issue** moved\nLinear\n"
            "[ABC-1](https://linear.test/ABC-1)\nOpen button",
        )

    def test_link_previews_are_skipped_unless_they_are_all_there_is(self):
        text = "see <https://example.test/a>"
        self.assertEqual(render(text, {"attachments": [LINK_PREVIEW]}), render(text))
        self.assertEqual(
            render("", {"attachments": [LINK_PREVIEW, {"text": "Real"}]}),
            "\nAttachment: Real",
        )
        self.assertEqual(
            render("", {"attachments": [LINK_PREVIEW]}),
            "\nAttachment: Preview title (https://example.test/a)\nPreview text",
        )

    def test_title_link_with_markup_characters_stays_a_single_link(self):
        link = "https://example.test/a*b*c/~d~e"
        attachment = {"id": 1, "title": "Build", "title_link": link}
        self.assertEqual(
            render("", {"attachments": [attachment]}),
            f"\nAttachment: Build ([{link}]({link}))",
        )
        for link in (
            "https://example.test/a[1](b)",
            "https://example.test/a b",
            "https://example.test/a|b>c<d",
            "https://example.test/`code`",
            "https://example.test/back\\slash",
        ):
            with self.subTest(link=link):
                message = render(
                    "", {"attachments": [{"title": "Build", "title_link": link}]}
                )
                self.assertRegex(message, r"^\nAttachment: Build \(\[.*\]\(\S+\)\)$")
                self.assertEqual(message.count("\n"), 1)

    def test_plain_title_link_is_left_bare(self):
        attachment = {"title": "Build", "title_link": "https://example.test/a?b=1&c=2"}
        self.assertEqual(
            render("", {"attachments": [attachment]}),
            "\nAttachment: Build (https://example.test/a?b=1&c=2)",
        )

    def test_unknown_shapes_are_ignored_without_failing(self):
        raw = {
            "attachments": [
                "text",
                {"text": 5, "title": None, "fields": "x", "blocks": {}},
                {"fields": [None, {"title": 3, "value": ["x"]}]},
            ],
            "blocks": [
                None,
                {"type": "section", "text": "plain"},
                {"type": "rich_text"},
            ],
        }
        self.assertEqual(render("", raw), PLACEHOLDER)


class BlockRenderTests(unittest.TestCase):
    def test_block_kit_blocks_fill_an_empty_message(self):
        blocks = [
            {"type": "header", "text": {"type": "plain_text", "text": "Weekly update"}},
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": "*Done* this week &amp; next"},
                "fields": [
                    {"type": "mrkdwn", "text": "*Owner*\n<@UONE>"},
                    {"type": "mrkdwn", "text": "*Due*\nFriday"},
                ],
            },
            {"type": "divider"},
            {
                "type": "context",
                "elements": [
                    {"type": "mrkdwn", "text": "Posted by <@UTWO>"},
                    {
                        "type": "image",
                        "image_url": "https://x/y.png",
                        "alt_text": "calendar",
                    },
                ],
            },
            {"type": "image", "image_url": "https://x/z.png", "alt_text": "chart"},
        ]
        self.assertEqual(
            render("", {"blocks": blocks}),
            "Weekly update\n**Done** this week & next\n**Owner**\n@one\n"
            "**Due**\nFriday\nPosted by @two\ncalendar\nchart",
        )

    def test_rich_text_block_becomes_slack_markup(self):
        def run(text, **style):
            return {"type": "text", "text": text, **({"style": style} if style else {})}

        block = {
            "type": "rich_text",
            "elements": [
                {
                    "type": "rich_text_section",
                    "elements": [
                        run("Deploy "),
                        run("finished", bold=True),
                        run(" for "),
                        {
                            "type": "link",
                            "url": "https://example.test/run/1",
                            "text": "run 1",
                        },
                        run(" with "),
                        {"type": "emoji", "name": "tada"},
                        run(" cc "),
                        {"type": "user", "user_id": "UONE"},
                        run(" & <team>"),
                    ],
                },
                {
                    "type": "rich_text_list",
                    "style": "bullet",
                    "elements": [
                        {"type": "rich_text_section", "elements": [run("first")]},
                        {"type": "rich_text_section", "elements": [run("second")]},
                    ],
                },
                {
                    "type": "rich_text_list",
                    "style": "ordered",
                    "indent": 1,
                    "elements": [
                        {"type": "rich_text_section", "elements": [run("one")]},
                    ],
                },
                {"type": "rich_text_quote", "elements": [run("quoted\nlines")]},
                {"type": "rich_text_preformatted", "elements": [run("a < b\nc")]},
            ],
        }
        self.assertEqual(
            render("", {"blocks": [block]}),
            "Deploy **finished** for [run 1](https://example.test/run/1) with :tada: "
            "cc @one & <team>\n"
            "\u2022 first\n\u2022 second\n  1. one\n> quoted\n> lines\n```\na < b\nc\n```",
        )

    def test_blocks_come_before_attachments_when_the_text_is_empty(self):
        raw = {
            "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": "Lead"}}],
            "attachments": [{"text": "Detail"}],
        }
        self.assertEqual(render("", raw), "Lead\nAttachment: Detail")

    def test_blocks_never_change_a_message_that_has_text(self):
        blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": "Elsewhere"}}]
        self.assertEqual(
            render("Fallback summary", {"blocks": blocks}), "Fallback summary"
        )


class PlaceholderAndFooterTests(unittest.TestCase):
    def test_placeholder_only_when_nothing_at_all_can_be_shown(self):
        for raw in (
            None,
            {},
            {"attachments": [], "blocks": [{"type": "divider"}]},
            {"attachments": [{"id": 1, "color": "000000"}]},
        ):
            with self.subTest(raw=raw):
                self.assertEqual(
                    render_history(row("", raw), USERS, {}), (PLACEHOLDER, False, True)
                )

    def test_files_or_reactions_alone_are_not_a_placeholder(self):
        files = [{"id": "F1", "name": "report.pdf"}]
        self.assertEqual(
            render_history(row("", {"blocks": []}, files=files), USERS, {}),
            ("\n\n_Files from Slack:_\n- report.pdf", False, False),
        )
        reactions = [{"name": "tada", "count": 1, "users": ["UONE"]}]
        self.assertEqual(
            render_history(row("", reactions=reactions), USERS, {}),
            ("\n\n_Reactions from Slack:_ :tada: \u00d71", False, False),
        )

    def test_footers_follow_attachment_content(self):
        files = [{"id": "F1", "name": "a.txt"}]
        reactions = [{"name": "tada", "count": 1, "users": ["UONE"]}]
        self.assertEqual(
            render(
                "",
                {"attachments": [{"text": "Body"}]},
                files=files,
                reactions=reactions,
            ),
            "\nAttachment: Body\n\n_Reactions from Slack:_ :tada: \u00d71"
            "\n\n_Files from Slack:_\n- a.txt",
        )

    def test_messages_without_bot_content_render_exactly_as_before(self):
        text = "*bold* <https://example.test|label> &amp; ```\ncode\n```"
        expected = "**bold** [label](https://example.test) & ```\ncode\n```"
        self.assertEqual(render(text), expected)
        self.assertEqual(render(text, {}), expected)
        self.assertEqual(
            render(text, {"blocks": [{"type": "rich_text", "elements": []}]}), expected
        )

    def test_rendering_is_deterministic_and_leaves_the_source_alone(self):
        source = row("Alex", {"attachments": [GITHUB, FIGMA], "blocks": []})
        before = copy.deepcopy(source)
        first = render_history(source, USERS, {})
        self.assertEqual(first, render_history(source, USERS, {}))
        self.assertEqual(source, before)

    def test_custom_emoji_aliases_apply_inside_attachments(self):
        source = row("", {"attachments": [{"text": ":party: done"}]})
        self.assertEqual(
            render_history(source, USERS, {}, {"party": "custom_party"})[0],
            "\nAttachment: :custom_party: done",
        )


class CapTests(unittest.TestCase):
    def lines(self, count):
        return "\n".join(f"line {index:05d} " + "x" * 50 for index in range(count))

    def test_long_attachment_is_cut_at_a_line_with_a_notice(self):
        body = self.lines(2000)
        message = render("Report", {"attachments": [{"text": body}]})
        self.assertLessEqual(len(message), NATIVE_POST_LIMIT)
        self.assertGreaterEqual(len(message), NATIVE_POST_LIMIT - 200)
        match = NOTICE.search(message)
        self.assertIsNotNone(match)
        self.assertEqual(match.end(), len(message))
        kept = message[: match.start()]
        full = "Report\nAttachment: " + body
        self.assertTrue(full.startswith(kept))
        self.assertEqual(full[len(kept)], "\n")
        self.assertEqual(int(match.group(1)), len(full) - len(kept))

    def test_post_that_fits_exactly_is_not_touched(self):
        fits = "y" * (NATIVE_POST_LIMIT - len("\nAttachment: "))
        message = render("", {"attachments": [{"text": fits}]})
        self.assertEqual(message, "\nAttachment: " + fits)
        too_long = render("", {"attachments": [{"text": fits + "y"}]})
        self.assertLessEqual(len(too_long), NATIVE_POST_LIMIT)
        self.assertGreaterEqual(len(too_long), NATIVE_POST_LIMIT - 1)
        self.assertRegex(too_long, NOTICE.pattern + "$")
        self.assertTrue(too_long.startswith("\nAttachment: yyyy"))

    def test_open_code_fence_is_closed_before_the_notice(self):
        body = "intro\n```\n" + self.lines(2000)
        message = render("", {"attachments": [{"text": body}]})
        match = NOTICE.search(message)
        self.assertIsNotNone(match)
        self.assertTrue(message[: match.start()].endswith("\n```"))
        self.assertEqual(message[: match.start()].count("```") % 2, 0)

    def test_footers_and_message_text_survive_the_cut(self):
        files = [{"id": "F1", "name": "a.txt"}]
        reactions = [{"name": "tada", "count": 2, "users": ["UONE"]}]
        message = render(
            "Report",
            {"attachments": [{"text": self.lines(2000)}]},
            files=files,
            reactions=reactions,
        )
        self.assertLessEqual(len(message), NATIVE_POST_LIMIT)
        self.assertTrue(message.startswith("Report\nAttachment: line 00000"))
        self.assertTrue(
            message.endswith(
                "\n\n_Reactions from Slack:_ :tada: \u00d72\n\n_Files from Slack:_\n- a.txt"
            )
        )
        self.assertEqual(len(NOTICE.findall(message)), 1)

    def test_text_is_shortened_only_when_it_cannot_fit_alone(self):
        text = "x" * NATIVE_POST_LIMIT
        self.assertEqual(render(text, {"attachments": [{"text": "extra"}]}), text)
        cut = render(text + "x")
        self.assertLessEqual(len(cut), NATIVE_POST_LIMIT)
        self.assertRegex(cut, NOTICE.pattern + "$")


class ImportedPostTests(unittest.TestCase):
    def setUp(self):
        self.archive = SimpleNamespace(
            workspace="TTEST01",
            sha256="a" * 64,
            files={},
            emoji_aliases={"party": "custom_party"},
        )
        self.users = {
            "UONE": {"username": "one", "kind": "human"},
            "UTWO": {"username": "two", "kind": "human"},
        }
        self.channels = {"DONE": {"kind": "direct", "members": ["UONE", "UTWO"]}}

    def post(self, source):
        source["_record_sha256"] = "b" * 64
        return native_post(source, self.archive, self.users, self.channels)

    def test_attachment_content_reaches_the_native_post(self):
        post = self.post(row("", {"attachments": [{"text": ":party: shipped"}]}))
        self.assertEqual(post["message"], "\nAttachment: :custom_party: shipped")
        metadata = post["props"]["chatapp_slack_import"]
        self.assertFalse(metadata["empty_message_placeholder"])
        self.assertEqual(
            metadata["original_text_sha256"], hashlib.sha256(b"").hexdigest()
        )
        self.assertEqual(
            metadata["rendered_sha256"],
            hashlib.sha256(post["message"].encode()).hexdigest(),
        )

    def test_truly_empty_message_keeps_the_placeholder_flag(self):
        post = self.post(row(""))
        self.assertEqual(post["message"], PLACEHOLDER)
        self.assertTrue(
            post["props"]["chatapp_slack_import"]["empty_message_placeholder"]
        )


class LegacyPostTests(unittest.TestCase):
    """Posts made from the flattened text export must still equal the new render."""

    FLATTENED = (
        "Deploy done\nAttachment: [example/repo] Pull request opened by "
        "<https://github.test/octo|octo>\n"
        "#12 Render attachments (https://github.test/example/repo/pull/12)\n"
        "First line\nSecond line\n"
        "Status: Open\nUnlabelled value\n"
        "<https://github.test/example/repo|example/repo>"
    )

    def attachment(self):
        return {
            **GITHUB,
            "fields": [
                {"title": "Status", "value": "Open"},
                {"title": "", "value": "Unlabelled value"},
            ],
        }

    def test_new_render_equals_the_flattened_text_render(self):
        flattened = row(self.FLATTENED)
        structured = row("Deploy done", {"attachments": [self.attachment()]})
        self.assertEqual(
            render_history(structured, USERS, {}), render_history(flattened, USERS, {})
        )

    def test_flattened_destination_post_is_representation_equivalent(self):
        fixture = test_importer.ImportTests("test_inspection_is_self_contained")
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        fixture.messages[0]["text"] = self.FLATTENED
        fixture.write()
        with Archive(fixture.source) as source:
            users = resolve_identities(source, fixture.targets())
            channels = channel_plans(source, users, "glide-vc")
            post = native_post(
                next(iter(source.messages.values())), source, users, channels
            )
        post.update(id="existing", user_id="m1", update_at=1)
        post["props"]["chatapp_slack_import"]["version"] = 1
        post["props"]["chatapp_slack_import"].pop("rendered_sha256")
        fixture.messages[0]["text"] = "Deploy done"
        fixture.messages[0]["slack_raw"] = {"attachments": [self.attachment()]}
        fixture.write()
        with Archive(fixture.source) as source:
            users = resolve_identities(source, fixture.targets())
            channels = channel_plans(source, users, "glide-vc")
            updates, conflicts, equivalent = plan_updates(
                source,
                users,
                channels,
                {(source.workspace, "DONE", fixture.messages[0]["ts"]): post},
            )
        self.assertEqual((updates, conflicts), ([], []))
        self.assertEqual(equivalent, [("DONE", fixture.messages[0]["ts"])])


if __name__ == "__main__":
    unittest.main()
