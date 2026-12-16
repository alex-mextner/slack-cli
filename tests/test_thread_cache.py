"""Focused regressions for reusing complete threads already read in history."""
import copy
import json
from pathlib import Path
import tempfile
import threading
import unittest

from slack_cli.export_api import ExportCancelled, Progress
from slack_cli.export_bundle import summary
from slack_cli.export_history import collect_threads, conversation_record
from slack_cli.export_records import normalize
from slack_cli.export_state import State

CHANNEL = "CEXAMPLE1"
OWNER = "UOWNER01"
ORIGIN = "https://fixture.slack.com"
ROOT = "1700000000.000001"
FIRST = "1700000001.000001"
LAST = "1700000002.000001"
CUTOFF = "1700000010.000001"
JOB = "thread:" + CHANNEL + ":" + ROOT
CACHE_SOURCE = "history_cache"


class RepliesAPI:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def call(self, method, **params):
        self.calls.append((method, params))
        if method != "conversations.replies":
            raise AssertionError(method)
        return {"ok": True, "messages": copy.deepcopy(self.rows)}


class TestHistoryThreadCache(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.sequence = 0
        self.root = {"ts": ROOT, "user": OWNER, "text": "root",
                     "reply_count": 2, "latest_reply": LAST}
        self.children = [
            {"ts": FIRST, "thread_ts": ROOT, "user": OWNER, "text": "first"},
            {"ts": LAST, "thread_ts": ROOT, "user": OWNER, "text": "last"},
        ]
        self.binding = {"workspace": "TEXAMPLE1", "owner": OWNER,
                        "scope": "all", "origin": ORIGIN, "output": "/fixture.zip"}

    def tearDown(self):
        self.tmp.cleanup()

    def state(self):
        self.sequence += 1
        state = State(Path(self.tmp.name) / str(self.sequence), self.binding)
        conversation = conversation_record({"id": CHANNEL}, "all")
        conversation["export_status"] = "complete"
        with state.transaction():
            state.set_meta("cutoff", CUTOFF)
            state.conversation(conversation)
            state.save_job("history:" + CHANNEL, {"done": True, "cursor": ""})
            for row in [self.root, *self.children]:
                state.add_message(normalize(CHANNEL, copy.deepcopy(row), OWNER, ORIGIN))
        return state

    def api(self):
        return RepliesAPI([self.root, *self.children])

    def collect(self, state, api=None, progress=None, cutoff=CUTOFF):
        api = api or self.api()
        collect_threads(api, state, OWNER, ORIGIN, cutoff, progress or Progress(), False)
        return api

    def replace_root(self, state, **changes):
        with state.transaction():
            state.add_message(normalize(CHANNEL, self.root | changes, OWNER, ORIGIN))

    def mutate_record(self, state, ts, update):
        record = state.get_message(CHANNEL, ts)
        update(record)
        with state.transaction():
            state.connection.execute("UPDATE messages SET data=? WHERE channel=? AND ts=?",
                                     (json.dumps(record), CHANNEL, ts))

    def expect_api(self, state):
        api = self.collect(state)
        self.assertEqual([method for method, _ in api.calls], ["conversations.replies"])
        self.assertNotEqual(state.job(JOB).get("completed_via"), CACHE_SOURCE)

    def test_complete_history_uses_stored_unique_replies_without_api(self):
        with self.state() as state:
            api = self.collect(state)
            self.assertEqual(api.calls, [])
            position = state.job(JOB)
            self.assertTrue(position["done"])
            self.assertEqual(position["completed_via"], CACHE_SOURCE)
            self.assertEqual(position["coverage"]["cutoff"], CUTOFF)
            self.assertEqual(position["coverage"]["reply_count"], 2)
            self.assertEqual(position["coverage"]["latest_reply"], LAST)
            self.assertEqual(state.count("messages"), 3)
            self.assertEqual(summary(state, self.binding, CUTOFF)["history_thread_cache_count"], 1)

    def test_missing_reply_uses_api_to_fill_gap(self):
        with self.state() as state:
            with state.transaction():
                state.connection.execute("DELETE FROM messages WHERE channel=? AND ts=?",
                                         (CHANNEL, FIRST))
            self.expect_api(state)
            self.assertIsNotNone(state.get_message(CHANNEL, FIRST))

    def test_excess_reply_is_not_cache_success(self):
        with self.state() as state:
            extra = self.children[0] | {"ts": "1700000001.500001"}
            with state.transaction():
                state.add_message(normalize(CHANNEL, extra, OWNER, ORIGIN))
            api = self.api()
            with self.assertRaisesRegex(RuntimeError, "completeness"):
                self.collect(state, api)
            self.assertEqual(len(api.calls), 1)
            self.assertFalse(state.job(JOB).get("done"))

    def test_uncertain_history_and_partial_thread_jobs_use_api(self):
        positions = [
            {"done": False, "cursor": "next"},
            {"done": True, "cursor": "next"},
            {"done": True, "unavailable": "channel_not_found"},
            {"done": 1},
            {},
        ]
        for position in positions:
            with self.subTest(position=position), self.state() as state:
                with state.transaction():
                    state.save_job("history:" + CHANNEL, position)
                self.expect_api(state)
        with self.state() as state:
            with state.transaction():
                state.save_job(JOB, {"done": False, "cursor": "partial-thread"})
            self.expect_api(state)

    def test_incomplete_conversation_status_and_limited_history_use_api(self):
        with self.state() as state:
            conversation = next(state.conversations())
            conversation["export_status"] = "pending"
            with state.transaction():
                state.conversation(conversation)
            self.expect_api(state)
        with self.state() as state:
            with state.transaction():
                state.issue("history_limited_by_slack", "history:" + CHANNEL,
                            channel_id=CHANNEL)
            self.expect_api(state)

    def test_unresolved_thread_exception_uses_api(self):
        for kind in ("thread_incomplete", "thread_unavailable"):
            with self.subTest(kind=kind), self.state() as state:
                with state.transaction():
                    state.issue(kind, CHANNEL + "/" + ROOT, reason="fixture")
                self.expect_api(state)
                self.assertEqual(state.count("issues"), 0)

    def test_exact_integer_count_and_latest_are_required(self):
        overrides = [
            {"reply_count": True}, {"reply_count": "2"}, {"reply_count": 2.0},
            {"reply_count": None}, {"reply_count": -1},
            {"latest_reply": FIRST}, {"latest_reply": None},
            {"latest_reply": "invalid"}, {"latest_reply": "1700000020.000001"},
        ]
        for changes in overrides:
            with self.subTest(changes=changes), self.state() as state:
                self.replace_root(state, **changes)
                self.expect_api(state)

    def test_persisted_cutoff_must_match_call(self):
        with self.state() as state:
            with state.transaction():
                state.set_meta("cutoff", "1700000009.000001")
            self.expect_api(state)

    def test_children_after_cutoff_are_not_reused(self):
        with self.state() as state:
            earlier = "1700000001.500001"
            with state.transaction():
                state.set_meta("cutoff", earlier)
            api = self.api()
            self.collect(state, api, cutoff=earlier)
            self.assertEqual(len(api.calls), 1)
            self.assertNotEqual(state.job(JOB).get("completed_via"), CACHE_SOURCE)

    def test_missing_root_is_repaired_through_api(self):
        with self.state() as state:
            with state.transaction():
                state.connection.execute("DELETE FROM messages WHERE channel=? AND ts=?",
                                         (CHANNEL, ROOT))
            self.expect_api(state)
            self.assertIsNotNone(state.get_message(CHANNEL, ROOT))

    def test_other_channel_reply_does_not_fill_gap(self):
        with self.state() as state:
            with state.transaction():
                state.connection.execute("UPDATE messages SET channel=? WHERE channel=? AND ts=?",
                                         ("COTHER01", CHANNEL, FIRST))
            self.expect_api(state)

    def test_invalid_normalized_or_raw_child_identity_uses_api(self):
        updates = [
            lambda row: row.update(channel_id="COTHER01"),
            lambda row: row.update(thread_ts="1700000000.000002"),
            lambda row: row.update(is_thread_reply=False),
            lambda row: row["slack_raw"].update(thread_ts="1700000000.000002"),
            lambda row: row["slack_raw"].update(ts=LAST),
            lambda row: row["slack_raw"].update(ts="invalid"),
            lambda row: row["slack_raw"].update(channel="COTHER01"),
        ]
        for update in updates:
            with self.subTest(update=updates.index(update)), self.state() as state:
                self.mutate_record(state, FIRST, update)
                self.expect_api(state)

    def test_inconsistent_root_identity_uses_api(self):
        updates = [
            lambda row: row.update(is_thread_reply=True),
            lambda row: row.update(ts=FIRST),
            lambda row: row["slack_raw"].update(thread_ts=FIRST),
            lambda row: row["slack_raw"].update(channel="COTHER01"),
        ]
        for update in updates:
            with self.subTest(update=updates.index(update)), self.state() as state:
                self.mutate_record(state, ROOT, update)
                self.expect_api(state)

    def test_valid_cache_checkpoint_is_rechecked_after_reopen(self):
        with self.state() as state:
            self.assertEqual(self.collect(state).calls, [])
            path = state.path
            before = state.job(JOB)
        with State(path, self.binding) as resumed:
            self.assertEqual(self.collect(resumed).calls, [])
            self.assertEqual(resumed.job(JOB), before)

    def test_cache_checkpoint_missing_child_is_repaired(self):
        with self.state() as state:
            self.collect(state)
            with state.transaction():
                state.connection.execute("DELETE FROM messages WHERE channel=? AND ts=?",
                                         (CHANNEL, FIRST))
            self.expect_api(state)
            self.assertIsNotNone(state.get_message(CHANNEL, FIRST))

    def test_changed_cache_evidence_cannot_be_blindly_reused(self):
        with self.state() as state:
            self.collect(state)
            position = state.job(JOB)
            position["coverage"] = {"cutoff": CUTOFF, "reply_count": 2}
            with state.transaction():
                state.save_job(JOB, position)
            self.expect_api(state)

    def test_changed_child_keys_recheck_even_when_count_and_latest_match(self):
        with self.state() as state:
            self.collect(state)
            replacement = self.children[0] | {"ts": "1700000001.500001"}
            with state.transaction():
                state.connection.execute("DELETE FROM messages WHERE channel=? AND ts=?",
                                         (CHANNEL, FIRST))
                state.add_message(normalize(CHANNEL, replacement, OWNER, ORIGIN))
            api = RepliesAPI([self.root, replacement, self.children[-1]])
            self.collect(state, api)
            self.assertEqual(len(api.calls), 1)
            self.assertNotEqual(state.job(JOB).get("completed_via"), CACHE_SOURCE)

    def test_api_completed_checkpoint_keeps_existing_behavior(self):
        with self.state() as state:
            position = {"done": True, "cursor": ""}
            with state.transaction():
                state.save_job(JOB, position)
                state.connection.execute("DELETE FROM messages WHERE channel=? AND ts=?",
                                         (CHANNEL, FIRST))
            self.assertEqual(self.collect(state).calls, [])
            self.assertEqual(state.job(JOB), position)

    def test_cancel_after_cache_commit_remains_resumable(self):
        with self.state() as state:
            cancelled = threading.Event()
            def callback(event):
                if event["stage"] == "threads":
                    cancelled.set()
            api = self.api()
            with self.assertRaises(ExportCancelled):
                self.collect(state, api, Progress(callback, cancelled))
            self.assertEqual(api.calls, [])
            self.assertEqual(state.job(JOB)["completed_via"], CACHE_SOURCE)
            self.assertEqual(self.collect(state).calls, [])


if __name__ == "__main__":
    unittest.main()
