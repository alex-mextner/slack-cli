"""Pinned Mattermost timestamp pagination must not omit or repeat boundary posts."""
import copy
import unittest
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

from slack_cli.migration_common import MigrationError
from slack_cli.mm_api import Mattermost

CHANNEL = "c" * 26


def post(index, created, **changes):
    row = {"id": "p" + str(index).zfill(25), "channel_id": CHANNEL,
           "user_id": "u" * 26, "create_at": created, "update_at": created,
           "delete_at": 0, "root_id": "", "message": "synthetic paging fixture", "props": {}}
    row.update(changes)
    return row


def payload(rows, extra=()):
    return {"order": [row["id"] for row in rows],
            "posts": {row["id"]: copy.deepcopy(row) for row in [*rows, *extra]},
            "prev_post_id": "", "next_post_id": ""}


class NativePostPages:
    """Model only native CreateAt sorting and its strictly exclusive before cursor."""
    def __init__(self, rows, *, reorder_ties=False, arriving=()):
        self.rows = copy.deepcopy(rows)
        self.reorder_ties = reorder_ties
        self.arriving = list(arriving)
        self.queries = []

    def request(self, method, path, **_kwargs):
        assert method == "GET"
        parsed = urlsplit(path)
        assert parsed.path == "/channels/" + CHANNEL + "/posts"
        query = {key: values[0] for key, values in parse_qs(parsed.query).items()}
        self.queries.append(query)
        assert len(self.queries) <= 8, "Pagination did not make bounded progress"
        if len(self.queries) == 2:
            self.rows.extend(copy.deepcopy(self.arriving))
        rows = list(self.rows)
        if self.reorder_ties:
            rows.sort(key=lambda row: row["id"], reverse=len(self.queries) % 2 == 0)
        rows.sort(key=lambda row: row["create_at"], reverse=True)
        before = query.get("before")
        if before:
            selected = [row for row in self.rows if row["id"] == before]
            assert len(selected) == 1, "The client used an unknown before cursor"
            rows = [row for row in rows if row["create_at"] < selected[0]["create_at"]]
        limit = int(query.get("per_page", 200))
        offset = int(query.get("page", 0)) * limit
        return payload(rows[offset:offset + limit])


class MattermostPostPagingTests(unittest.TestCase):
    def client(self, request):
        client = Mattermost("https://mattermost.example.invalid", "synthetic-token")
        client.request = request
        return client

    def test_equal_millisecond_boundary_is_complete_when_native_tie_order_changes(self):
        newer = [post(i, 2000 - i) for i in range(197)]
        tied = [post(i, 1803) for i in range(197, 203)]
        older = [post(i, 1700 - i) for i in range(203, 208)]
        rows = newer + tied + older
        server = NativePostPages(rows, reorder_ties=True)
        actual = list(self.client(server.request).posts(CHANNEL))
        self.assertEqual(len(actual), len(rows))
        self.assertEqual({row["id"] for row in actual}, {row["id"] for row in rows})
        self.assertEqual(sum(row["create_at"] == 1803 for row in actual), 6)
        self.assertTrue(all(int(query.get("page", 0)) == 0 for query in server.queries))
        self.assertTrue(all("before" in query for query in server.queries[1:]))

    def test_new_live_post_does_not_shift_the_remaining_history(self):
        rows = [post(i, 2000 - i) for i in range(403)]
        arriving = post(999, 9000)
        server = NativePostPages(rows, arriving=[arriving])
        actual = list(self.client(server.request).posts(CHANNEL))
        self.assertEqual(len(actual), len(rows))
        self.assertEqual({row["id"] for row in actual}, {row["id"] for row in rows})
        self.assertNotIn(arriving["id"], {row["id"] for row in actual})

    def test_short_terminal_page_keeps_replies_and_ignores_extra_parent_metadata(self):
        parent = post(700, 5)
        rows = [post(1, 100), post(2, 99, root_id=parent["id"]), post(3, 99)]
        request = Mock(return_value=payload(rows, extra=[parent]))
        actual = list(self.client(request).posts(CHANNEL))
        self.assertEqual(actual, rows)
        request.assert_called_once()
        query = parse_qs(urlsplit(request.call_args.args[1]).query)
        self.assertEqual(query.get("skipFetchThreads"), ["true"])
        self.assertEqual(query.get("collapsedThreads"), ["false"])

    def test_cycling_or_wrong_before_response_fails_without_looping(self):
        first = [post(i, 2000 - i) for i in range(200)]
        wrong = [post(900, 9000), first[-1]]
        for second in (first, wrong):
            with self.subTest(cycling=second is first):
                request = Mock(side_effect=[payload(first), payload(second)])
                with self.assertRaises(MigrationError):
                    list(self.client(request).posts(CHANNEL))
                self.assertLessEqual(request.call_count, 2)

    def test_missing_held_boundary_post_is_reported_instead_of_silent_completion(self):
        first = [post(i, 2000 - i) for i in range(200)]
        second = [post(300, 1000)]
        request = Mock(side_effect=[payload(first), payload(second)])
        with self.assertRaises(MigrationError):
            list(self.client(request).posts(CHANNEL))

    def test_unpageable_full_timestamp_group_fails_closed(self):
        server = NativePostPages([post(i, 1000) for i in range(201)])
        with self.assertRaises(MigrationError):
            list(self.client(server.request).posts(CHANNEL))
        self.assertLessEqual(len(server.queries), 2)

    def test_malformed_or_cross_channel_ordered_records_are_not_accepted(self):
        invalid = [
            payload([post(1, 100, channel_id="d" * 26)]),
            {"order": [post(1, 100)["id"]], "posts": {post(1, 100)["id"]: post(2, 100)}},
            payload([post(1, True)]),
            payload([post(1, 100), post(2, 101)]),
            {"order": [post(1, 100)["id"]], "posts": {}},
            payload([post(1, 100), post(1, 100)]),
        ]
        for case, page in enumerate(invalid):
            with self.subTest(case=case):
                request = Mock(return_value=page)
                with self.assertRaises(MigrationError):
                    list(self.client(request).posts(CHANNEL))


if __name__ == "__main__":
    unittest.main()
