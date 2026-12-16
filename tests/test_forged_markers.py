"""A member can write any props on a post; only an import's own time makes a marker count."""
import unittest

from slack_cli.import_target import imported_key, keep_recorded_authors, scan_posts
from slack_cli.migration_common import MigrationError

WORKSPACE, CHANNEL, TS = "TNATIVE01", "CPUBLIC", "1700000000.000001"
IMPORTED_AT = 1700000000000
TARGET = "t" * 26


def marker(**values):
    return {"chatapp_slack_import": {"workspace_id": WORKSPACE, "channel_id": CHANNEL, "ts": TS, **values}}


def post(identifier, *, created=IMPORTED_AT, author="a" * 26, props=None):
    return {"id": identifier * 26, "channel_id": TARGET, "user_id": author, "create_at": created,
            "props": marker() if props is None else props}


class Client:
    def __init__(self, posts):
        self.saved = posts

    def posts(self, _channel):
        return iter(self.saved)


def scan(posts):
    return scan_posts(Client(posts), WORKSPACE, {"plan": {"target_id": TARGET}})


class ForgedMarkers(unittest.TestCase):
    def test_a_genuine_import_is_recognised_by_its_slack_time(self):
        genuine = post("g")
        self.assertEqual(scan([genuine]), {(WORKSPACE, CHANNEL, TS): genuine})

    def test_a_member_post_carrying_the_marker_is_an_ordinary_post(self):
        forged = post("f", created=1796000000123, author="b" * 26)
        self.assertEqual(scan([forged]), {})
        self.assertIsNone(imported_key(forged, WORKSPACE))

    def test_forged_duplicates_cannot_abort_every_later_import(self):
        genuine = post("g")
        forgeries = [post("x", created=1796000000001), post("y", created=1796000000002)]
        self.assertEqual(list(scan([forgeries[0], genuine, forgeries[1]])), [(WORKSPACE, CHANNEL, TS)])

    def test_a_forgery_cannot_take_over_the_author_of_a_real_message(self):
        genuine = post("g", author="a" * 26)
        forged = post("f", created=1796000000001, author="b" * 26,
                      props=marker(user_id="UATTACKER"))
        existing = scan([forged, genuine])
        archive = type("Archive", (), {"workspace": WORKSPACE, "messages": {
            (CHANNEL, TS): {"channel_id": CHANNEL, "ts": TS, "user_id": "UREAL"}}})()
        self.assertEqual(keep_recorded_authors(archive, {"UREAL": {}}, [], existing), [])
        self.assertEqual(archive.messages[(CHANNEL, TS)]["user_id"], "UREAL")

    def test_two_genuine_posts_for_one_key_are_still_a_conflict(self):
        with self.assertRaisesRegex(MigrationError, "duplicate_destination_source_key"):
            scan([post("g"), post("h")])

    def test_malformed_markers_are_ignored_without_a_crash(self):
        shapes = [{}, [], "marker", {"chatapp_slack_import": []}, {"chatapp_slack_import": "x"},
                  marker(ts=5), marker(ts="not-a-time"), marker(channel_id=None),
                  {"chatapp_slack_import": {"workspace_id": "TOTHER", "channel_id": CHANNEL, "ts": TS}}]
        for props in shapes:
            with self.subTest(props=props):
                self.assertEqual(scan([post("m", props=props)]), {})

    def test_the_older_source_ts_spelling_is_still_recognised(self):
        legacy = post("l", props={"chatapp_slack_import": {"workspace_id": WORKSPACE, "channel_id": CHANNEL,
                                                           "source_ts": TS}})
        self.assertEqual(list(scan([legacy])), [(WORKSPACE, CHANNEL, TS)])


if __name__ == "__main__":
    unittest.main()
