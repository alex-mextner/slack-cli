"""A message longer than a post may be is cut with a notice and recorded; it never stops the import."""
import hashlib
import re
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_importer
from test_native_preflight import EmptyDestination
from slack_cli import importer
from slack_cli.import_bundle import native_post
from slack_cli.import_updates import plan_updates
from slack_cli.migration_common import NATIVE_POST_LIMIT

NOTICE = re.compile(r"\n\n_\[Truncated to fit the Mattermost post size limit: (\d+) "
                    r"characters of Slack content omitted\.\]_")
LONG = "\n".join("line %05d " % index + "x" * 50 for index in range(700))
USERS = {"UONE": {"username": "one", "kind": "human"}, "UTWO": {"username": "two", "kind": "human"}}
TS = "1700000000.000001"


def row(text, **extra):
    return {"channel_id": "DONE", "ts": TS, "user_id": "UONE", "text": text, "files": [], "reactions": [],
            "_record_sha256": "b" * 64, **extra}


class Limited(EmptyDestination):
    """A destination that says what the largest post it stores is, as Mattermost's client config does."""

    def __init__(self, users, limit=None):
        super().__init__(users)
        self.limit = limit

    def request(self, method, path, data=None, raw=False):
        value = super().request(method, path, data, raw)
        if path == "/config/client?format=old" and self.limit is not None:
            value = {**value, "MaxPostSize": str(self.limit)}
        return value


class StatedLimit(unittest.TestCase):
    def test_what_the_server_states_is_trusted_only_when_it_is_a_whole_number(self):
        from slack_cli.migration_common import post_limit
        self.assertEqual((post_limit({"MaxPostSize": "4000"}), post_limit({"MaxPostSize": "16383"})), (4000, 16383))
        for value in (None, "", "0", "-5", "12.5", "\u00b2", "abc", 4000):
            with self.subTest(value=value):
                self.assertEqual(post_limit({"MaxPostSize": value}), NATIVE_POST_LIMIT)
        self.assertEqual(post_limit({}), NATIVE_POST_LIMIT)


class Preview(unittest.TestCase):
    def setUp(self):
        self.fixture = test_importer.ImportTests("test_inspection_is_self_contained")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)

    def preview(self, text, limit=None):
        self.fixture.messages[0]["text"] = text
        self.fixture.write()
        client = Limited(self.fixture.targets(), limit)
        with patch.object(importer, "Mattermost", return_value=client):
            return importer.import_archive(self.fixture.source, client.origin, client.token,
                                           state_dir=self.fixture.root / "state")

    def test_a_forty_thousand_character_message_is_previewed_as_cut_not_refused(self):
        text = "\n".join("line %05d " % index + "x" * 50 for index in range(650))
        self.assertGreater(len(text), 39000)
        cut = self.preview(text)["truncated_messages"]
        self.assertEqual((cut["count"], cut["messages"][0]["channel_id"], cut["messages"][0]["ts"]), (1, "DONE", TS))
        self.assertEqual(cut["omitted_characters"], cut["messages"][0]["omitted_characters"])
        self.assertGreater(cut["omitted_characters"], len(text) - NATIVE_POST_LIMIT)
        self.assertLess(cut["omitted_characters"], len(text))

    def test_a_message_that_fits_is_not_reported(self):
        self.assertNotIn("truncated_messages", self.preview("x" * NATIVE_POST_LIMIT))

    def test_the_limit_the_server_states_is_the_one_used(self):
        text = "y " * 3000
        self.assertNotIn("truncated_messages", self.preview(text))
        self.assertEqual(self.preview(text, limit=4000)["truncated_messages"]["count"], 1)


class CutPost(unittest.TestCase):
    def setUp(self):
        self.archive = SimpleNamespace(workspace="TTEST01", sha256="a" * 64, files={}, emoji_aliases={},
                                       messages={})
        self.channels = {"DONE": {"kind": "direct", "members": ["UONE", "UTWO"]}}

    def post(self, source, limit=None):
        if limit is not None:
            self.archive.post_limit = limit
        return native_post(source, self.archive, USERS, self.channels)

    def test_the_post_is_cut_at_the_limit_and_says_how_much_is_gone(self):
        post = self.post(row(LONG))
        message, metadata = post["message"], post["props"]["chatapp_slack_import"]
        self.assertLessEqual(len(message), NATIVE_POST_LIMIT)
        self.assertGreaterEqual(len(message), NATIVE_POST_LIMIT - 1100)
        match = NOTICE.search(message)
        self.assertEqual(match.end(), len(message))
        kept = message[:match.start()]
        self.assertTrue(LONG.startswith(kept))
        self.assertEqual(LONG[len(kept)], "\n")
        self.assertEqual(int(match.group(1)), len(LONG) - len(kept))
        self.assertEqual(metadata["omitted_characters"], len(LONG) - len(kept))
        self.assertEqual(metadata["original_text_sha256"], hashlib.sha256(LONG.encode()).hexdigest())

    def test_the_cut_is_deterministic_and_an_imported_cut_post_needs_no_update(self):
        first = self.post(row(LONG))
        self.assertEqual(first, self.post(row(LONG)))
        self.archive.messages = {("DONE", TS): row(LONG)}
        existing = {**first, "id": "p" * 26, "user_id": "m1", "channel_id": "c" * 26, "update_at": 0}
        users = {"UONE": {"username": "one", "kind": "human", "id": "m1"}, "UTWO": USERS["UTWO"]}
        result = plan_updates(self.archive, users, self.channels, {("TTEST01", "DONE", TS): existing})
        self.assertEqual(result, ([], [], []))

    def test_a_text_exactly_at_the_limit_is_untouched(self):
        post = self.post(row("x" * NATIVE_POST_LIMIT))
        self.assertEqual(post["message"], "x" * NATIVE_POST_LIMIT)
        self.assertNotIn("omitted_characters", post["props"]["chatapp_slack_import"])

    def test_a_message_without_text_keeps_its_footers_when_the_notice_does_not_fit_beside_them(self):
        from slack_cli.migration_render import file_footer
        limit = 1000
        files = [{"id": "F%d" % i, "name": "document-%03d.pdf" % i} for i in range(80)]
        count = next(n for n in range(1, 80) if len(file_footer(files[:n])) > limit - 60)
        source = row("", slack_raw={"attachments": [{"text": "added content " * 200}]}, files=files[:count])
        self.archive.post_limit = limit
        post = native_post(source, self.archive, USERS, self.channels, allow_missing=True)
        self.assertEqual(post["message"], file_footer(files[:count]))
        self.assertGreater(post["props"]["chatapp_slack_import"]["omitted_characters"], 0)

    def test_a_body_is_never_longer_than_the_limit(self):
        from slack_cli.migration_render import render_post
        reactions = [{"name": "emoji_%02d" % i, "count": 1, "users": ["UONE"]} for i in range(60)]
        for text in ("", "short", LONG):
            with self.subTest(text=text[:5]):
                message = render_post(row(text, reactions=reactions), USERS, {}, limit=300)[0]
                self.assertLessEqual(len(message), 300)
                self.assertIsNotNone(NOTICE.search(message))

    def test_the_servers_own_limit_applies_to_the_post(self):
        post = self.post(row("y " * 3000), limit=4000)
        self.assertLessEqual(len(post["message"]), 4000)
        self.assertIsNotNone(NOTICE.search(post["message"]))

    def test_the_footers_and_a_closed_fence_survive_the_cut(self):
        from slack_cli.migration_render import render_post
        reactions = [{"name": "tada", "count": 2, "users": ["UONE"]}]
        message = render_post(row("```\n" + LONG, reactions=reactions), USERS, {})[0]
        self.assertLessEqual(len(message), NATIVE_POST_LIMIT)
        self.assertTrue(message.endswith("\n\n_Reactions from Slack:_ :tada: \u00d72"))
        before = message[:NOTICE.search(message).start()]
        self.assertTrue(before.endswith("\n```"))
        self.assertEqual(len(NOTICE.findall(message)), 1)


if __name__ == "__main__":
    unittest.main()
