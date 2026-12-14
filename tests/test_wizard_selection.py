"""The selected archive is explicit and cannot survive a new export selection."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from slack_cli.auth_store import ProfileStore
from slack_cli.wizard_jobs import MigrationJobs


class WizardSelectionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="slack-cli-selection-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.jobs = MigrationJobs(ProfileStore(self.root / "profiles"), root=self.root / "jobs")
        self.jobs.parameters.update(workspace="TEXAMPLE1", output=str(self.root / "fresh.zip"),
                                    archive=str(self.root / "old.zip"), source="archive")
        self.jobs.job = {"status": "completed", "kind": "export", "archive": str(self.root / "old.zip"),
                         "events": [], "cancellable": False}

    def tearDown(self):
        if self.jobs.worker:
            self.jobs.worker.join(timeout=3)

    def start_and_wait(self, kind, values):
        self.jobs.start(kind, values)
        self.jobs.worker.join(timeout=3)
        self.assertFalse(self.jobs.worker.is_alive())
        self.assertNotEqual(self.jobs.job["status"], "error", self.jobs.job.get("error"))

    def test_slack_source_does_not_reuse_a_previous_completed_archive(self):
        credential = {"workspace_id": "TEXAMPLE1", "access_token": "synthetic"}
        with patch("slack_cli.auth.ensure", return_value=credential), patch(
                "slack_cli.exporter.export", return_value={"export_state": "complete"}) as export, patch.object(
                self.jobs, "_import") as prepare:
            self.start_and_wait("prepare", {"source": "slack", "scope": "all"})
        export.assert_called_once()
        self.assertEqual(export.call_args.args[1], "all")
        self.assertEqual(prepare.call_args.args[1]["archive"], str(self.root / "fresh.zip"))
        self.assertEqual(self.jobs.parameters["source"], "archive")

    def test_explicit_archive_source_does_not_export_the_scope_controls(self):
        with patch("slack_cli.exporter.export") as export, patch.object(self.jobs, "_import") as prepare:
            self.start_and_wait("prepare", {"source": "archive", "scope": "all"})
        export.assert_not_called()
        self.assertEqual(prepare.call_args.args[1]["archive"], str(self.root / "old.zip"))

    def test_new_export_clears_completed_job_and_restore_without_losing_destination(self):
        self.jobs.parameters.update(ssh_host="configured-alias", identity_map={"UOWNER01": "owner"})
        before = self.jobs.parameters.get("selection_id")
        values = self.jobs.new_export()
        restored = MigrationJobs(self.jobs.store, root=self.root / "jobs")
        self.assertEqual(values["archive"], "")
        self.assertEqual(values["source"], "slack")
        self.assertNotEqual(values["selection_id"], before)
        self.assertEqual(restored.parameters["archive"], "")
        self.assertEqual(restored.job["status"], "idle")
        self.assertNotIn("archive", restored.job)
        self.assertEqual(restored.parameters["ssh_host"], "configured-alias")
        self.assertEqual(restored.parameters["identity_map"], {"UOWNER01": "owner"})

    def test_initial_archive_replaces_previous_job_binding(self):
        self.jobs._persist()
        selected = self.root / "selected.zip"
        restored = MigrationJobs(self.jobs.store, root=self.root / "jobs", initial_archive=selected)
        self.assertEqual(restored.parameters["source"], "archive")
        self.assertEqual(restored.parameters["archive"], str(selected))
        self.assertEqual(restored.job["status"], "idle")

    def test_changed_source_cannot_execute_old_preview(self):
        self.jobs.job = {"status": "preview", "result": {"plan_digest": "old-preview"}}
        with self.assertRaisesRegex(ValueError, "settings changed"):
            self.jobs.start("import", {"source": "slack"})

    def test_old_browser_selection_cannot_start_after_new_export(self):
        previous = self.jobs.parameters.get("selection_id", "old-selection")
        self.jobs.new_export()
        with self.assertRaisesRegex(ValueError, "selection changed"):
            self.jobs.start("prepare", {"selection_id": previous, "source": "archive", "archive": "/old.zip"})

    def test_empty_archive_selection_and_archive_export_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "archive"):
            self.jobs.start("prepare", {"source": "archive", "archive": ""})
        with self.assertRaisesRegex(ValueError, "Slack"):
            self.jobs.start("export", {"source": "archive"})


if __name__ == "__main__":
    unittest.main()
