"""Native audit acceptance rejects unrelated notices and replay duplicates."""
import unittest
from native_memberships import assert_notices


class AuditTests(unittest.TestCase):
    def setUp(self):
        self.plan = [{"post_type": "system_add_to_channel", "channel_name": "private",
                      "actor_id": "owner", "user_id": "member"}]
        self.posts = {"post-one": {"type": "system_add_to_channel", "channel_name": "private",
                                   "user_id": "owner", "props": {"addedUserId": "member"}}}

    def test_exact_expected_native_notice(self):
        self.assertEqual(assert_notices(self.posts, self.plan), 1)

    def test_unexpected_type_channel_or_actor_is_rejected(self):
        for key, value in [("type", "system_header_change"), ("channel_name", "other"), ("user_id", "other")]:
            with self.subTest(key=key):
                altered = {"post-one": {**self.posts["post-one"], key: value}}
                with self.assertRaises(AssertionError):
                    assert_notices(altered, self.plan)
        altered = {"post-one": {**self.posts["post-one"], "props": {"addedUserId": "other"}}}
        with self.assertRaises(AssertionError):
            assert_notices(altered, self.plan)

    def test_missing_or_duplicate_notice_is_rejected(self):
        with self.assertRaises(AssertionError):
            assert_notices({}, self.plan)
        with self.assertRaises(AssertionError):
            assert_notices({**self.posts, "duplicate": self.posts["post-one"]}, self.plan)

    def test_replay_accepts_no_new_notices(self):
        self.assertEqual(assert_notices({}, []), 0)
        with self.assertRaises(AssertionError):
            assert_notices(self.posts, [])


if __name__ == "__main__":
    unittest.main()
