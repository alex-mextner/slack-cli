"""Unavailable history remains explicit when a saved export is resumed."""
import copy
from pathlib import Path
import tempfile
import unittest

from slack_cli.export_api import Progress
from slack_cli.export_history import collect_histories, conversation_record
from slack_cli.export_state import State

CHANNEL = "DTESTBOT"
OWNER = "UOWNER01"
CUTOFF = "1700000010.000001"
ORIGIN = "https://fixture.slack.com"


class NoRequests:
    def call(self, method, **params):
        raise AssertionError("completed history must not be requested again")


class TestHistoryResumeStatus(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = State(Path(self.tmp.name), {"workspace": "TTEST01", "owner": OWNER})
        self.conversation = conversation_record(
            {"id": CHANNEL, "is_im": True, "user": "USLACKBOT"}, "all")
        self.conversation["members"] = [OWNER, "USLACKBOT"]
        with self.state.transaction():
            self.state.set_meta("cutoff", CUTOFF)
            self.state.save_job("members:" + CHANNEL, {"done": True})

    def tearDown(self):
        self.state.close()
        self.tmp.cleanup()

    def seed(self, status, unavailable):
        row = copy.deepcopy(self.conversation)
        row["export_status"] = status
        if status == "unavailable":
            row["unavailable_reason"] = "channel_not_found"
        position = {"done": True, "cursor": ""}
        if unavailable:
            position["unavailable"] = "channel_not_found"
        with self.state.transaction():
            self.state.conversation(row)
            self.state.save_job("history:" + CHANNEL, position)

    def collect(self):
        collect_histories(NoRequests(), self.state, OWNER, ORIGIN, CUTOFF, Progress())
        return next(self.state.conversations())

    def test_resumed_unavailable_history_retains_reason_and_exception(self):
        self.seed("unavailable", True)
        with self.state.transaction():
            self.state.issue("conversation_unavailable", CHANNEL, reason="channel_not_found")
        result = self.collect()
        self.assertEqual(result["export_status"], "unavailable")
        self.assertEqual(result["unavailable_reason"], "channel_not_found")
        self.assertEqual(self.state.count("issues"), 1)
        self.assertEqual(self.state.job("history:" + CHANNEL)["unavailable"], "channel_not_found")

    def test_pending_conversation_reconciles_committed_history_after_crash(self):
        self.seed("pending", True)
        result = self.collect()
        self.assertEqual(result["export_status"], "unavailable")
        self.assertEqual(result["unavailable_reason"], "channel_not_found")
        self.assertEqual(self.state.count("issues"), 1)
        self.seed("pending", False)
        result = self.collect()
        self.assertEqual(result["export_status"], "complete")
        self.assertNotIn("unavailable_reason", result)
        self.assertEqual(self.state.count("issues"), 0)


if __name__ == "__main__":
    unittest.main()
