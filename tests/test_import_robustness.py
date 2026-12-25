"""Damaged records, bot authors, emoji names, squatted channels and the saved preview."""
from pathlib import Path
from types import SimpleNamespace
import json
import tempfile
import unittest

from slack_cli.auth_store import ProfileStore
from slack_cli.import_bundle import _edited_ts
from slack_cli.import_channels import channel_plans
from slack_cli.import_target import (
    adoption_candidates, bind_channels, require_confirmed_adoption, scan_posts, verify_channel_workspaces)
from slack_cli.migration_common import MigrationError
from slack_cli.migration_messages import FRIENDLY
from slack_cli.wizard_jobs import MigrationJobs
from test_channel_legacy_binding import Client, OWNER, SOURCE, TARGET, TEAM, USERS, WORKSPACE

MARKER = "Historical Slack workspace " + WORKSPACE + " conversation " + SOURCE


class SlackRecord(unittest.TestCase):
    def test_a_damaged_record_is_named_instead_of_crashing(self):
        row = {"channel_id": "C1", "ts": "1700000000.000001"}
        self.assertIsNone(_edited_ts(row))
        self.assertIsNone(_edited_ts({**row, "slack_raw": {}}))
        self.assertEqual(_edited_ts({**row, "slack_raw": {"edited": {"ts": "1.2"}}}), "1.2")
        for raw in ("text", [1], {"edited": "yes"}, {"edited": ["x"]}):
            with self.subTest(raw=raw), self.assertRaises(MigrationError) as raised:
                _edited_ts({**row, "slack_raw": raw})
            self.assertEqual(raised.exception.code, "invalid_slack_record")
            self.assertEqual(raised.exception.details["channel_id"], "C1")

    def test_every_new_error_has_its_next_step(self):
        for code in ("invalid_slack_record", "invalid_emoji_name", "destination_emoji_conflict"):
            self.assertIn(code, FRIENDLY)


class SquattedChannel(unittest.TestCase):
    def test_a_private_channel_a_member_marked_is_not_a_membership_conflict(self):
        """Its members are the squatter's own; the stop is about the channel, and names it."""
        client = Client()
        conversations = {SOURCE: {"id": SOURCE, "name": "engineering", "type": "Private Channel",
                                  "members": ["UOWNER01", "UMEMBER1"]}}
        archive = SimpleNamespace(workspace=WORKSPACE, owner="UOWNER01", conversations=conversations,
                                  messages={(SOURCE, "1700000000.000001"): {}})
        client.regular = [{**TARGET, "id": "a" * 26, "name": "engineering", "type": "P",
                           "creator_id": "m" * 26, "purpose": MARKER}]
        client.members = lambda _channel: [{"user_id": "s" * 26}]
        plans = channel_plans(archive, USERS, TEAM["name"])
        bind_channels(client, archive, USERS, plans, TEAM)
        with self.assertRaises(MigrationError) as raised:
            verify_channel_workspaces(client, archive, USERS, plans, TEAM, scan_posts(client, WORKSPACE, plans),
                                      operator_id=OWNER)
            require_confirmed_adoption(adoption_candidates(plans), ())
        self.assertEqual(raised.exception.code, "channel_adoption_unconfirmed")
        with self.assertRaises(MigrationError) as raised:
            require_confirmed_adoption(adoption_candidates(plans), "all")  # nor can a person confirm it
        self.assertEqual(raised.exception.code, "channel_adoption_unfit")


class SavedPreview(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def jobs(self):
        return MigrationJobs(ProfileStore(self.root / "profiles"), root=self.root / "jobs")

    def test_a_whole_workspace_preview_survives_a_restart_and_is_written_once(self):
        jobs = self.jobs()
        plan = [{"channel_id": str(number), "username": "member" * 8} for number in range(20000)]
        jobs.job = {"status": "preview", "result": {"plan_digest": "d" * 64, "membership_plan": plan}}
        jobs._persist()
        result = self.root / "jobs/last-job-result.json"
        written = result.stat().st_mtime_ns
        jobs.job["stage"] = "preview"
        jobs._persist()
        self.assertEqual(result.stat().st_mtime_ns, written)
        self.assertLess((self.root / "jobs/last-job.json").stat().st_size, 65536)
        self.assertEqual(self.jobs().job["result"]["membership_plan"], plan)

    def test_a_preview_whose_result_is_gone_says_so_and_cannot_be_imported(self):
        jobs = self.jobs()
        jobs.job = {"status": "preview", "result": {"plan_digest": "d" * 64}}
        jobs._persist()
        (self.root / "jobs/last-job-result.json").unlink()
        reopened = self.jobs()
        self.assertEqual(reopened.job["status"], "interrupted")
        self.assertIn("Prepare the migration again", reopened.job["error"])
        with self.assertRaisesRegex(ValueError, "Prepare and review"):
            reopened.start("import", {})

    def test_the_result_of_another_selection_is_not_used(self):
        jobs = self.jobs()
        jobs.job = {"status": "preview", "result": {"plan_digest": "d" * 64}}
        jobs._persist()
        path = self.root / "jobs/last-job-result.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "selection_id": "other"}))
        self.assertEqual(self.jobs().job["status"], "interrupted")


if __name__ == "__main__":
    unittest.main()
