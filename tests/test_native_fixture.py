"""The native acceptance fixture really contains the equal-millisecond group it reports on."""
from collections import Counter
import unittest

import native_acceptance
from slack_cli.migration_common import timestamp


class PagingFixture(unittest.TestCase):
    def setUp(self):
        self.rows = native_acceptance.paging_messages()
        self.milliseconds = [timestamp(row["ts"])[1] for row in self.rows]

    def test_a_long_run_shares_one_millisecond_with_distinct_slack_timestamps(self):
        stamps = [row["ts"] for row in self.rows]
        self.assertEqual(len(stamps), native_acceptance.PAGING_POSTS)
        self.assertEqual(len(set(stamps)), len(stamps))
        self.assertEqual(self.milliseconds, sorted(self.milliseconds))
        shared = Counter(self.milliseconds).most_common(1)[0][1]
        self.assertEqual(shared, native_acceptance.EQUAL_MS_LAST - native_acceptance.EQUAL_MS_FIRST + 1)
        self.assertGreaterEqual(shared, 30)

    def test_the_first_page_boundary_falls_inside_the_run_despite_newer_system_posts(self):
        newest_first = sorted(self.milliseconds, reverse=True)
        for newer in range(0, 25):
            with self.subTest(newer_system_posts=newer):
                last_on_first_page = newest_first[199 - newer]
                first_on_next_page = newest_first[200 - newer]
                self.assertEqual(last_on_first_page, first_on_next_page)

    def test_the_importer_reads_every_post_of_the_run_across_the_page_boundary(self):
        from slack_cli.mm_api import Mattermost
        from test_mm_posts_paging import CHANNEL, NativePostPages, post
        for newer in (0, 2, 7):
            with self.subTest(newer_system_posts=newer):
                rows = [post(index, created) for index, created in enumerate(self.milliseconds)]
                rows += [post(1000 + step, 9_000_000_000_000 + step) for step in range(newer)]
                client = Mattermost("https://mattermost.example.invalid", "synthetic-token")
                client.request = NativePostPages(rows, reorder_ties=True).request
                self.assertEqual({row["id"] for row in client.posts(CHANNEL)}, {row["id"] for row in rows})

    def test_the_posts_have_different_text_so_none_is_a_duplicate(self):
        texts = [row["text"] for row in self.rows]
        self.assertEqual(len(set(texts)), len(texts))


if __name__ == "__main__":
    unittest.main()
