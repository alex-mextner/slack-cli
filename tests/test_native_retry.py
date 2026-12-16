"""Native retry must retire failed state while reusing pending and completed jobs."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from slack_cli import importer
from slack_cli.migration_common import MigrationError


class NativeClient:
    native_socket = None

    def __init__(self, status="error"):
        self.status = status
        self.calls = []
        self.uploads = []
        self.waits = []
        self.listed_jobs = []

    def request(self, method, path, data=None):
        self.calls.append((method, path))
        if method != "GET":
            raise AssertionError("Checkpoint lookup may not write to Mattermost")
        if path == "/jobs/old-job":
            return {"id": "old-job", "status": self.status}
        if path == "/jobs/type/import_process?page=0&per_page=100":
            return self.listed_jobs
        raise AssertionError("Unexpected job request: " + path)

    def upload(self, path, checkpoint, progress=None, binding=None):
        self.uploads.append({"path": path, "checkpoint_existed": checkpoint.exists(),
                             "binding": binding})
        checkpoint.write_text(json.dumps({"id": "fresh-upload", "binding": binding}))
        return "fresh-upload_native.zip"

    def wait_job(self, identifier, progress=None):
        self.waits.append(identifier)
        return {"id": identifier, "status": "success"}

    def cancel_job(self, identifier):
        raise AssertionError("A successful fixture job must not be canceled")


class NativeRetryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.path = self.root / "native.zip"
        self.path.write_bytes(b"synthetic native archive")
        self.bundle = {"path": str(self.path), "sha256": hashlib.sha256(self.path.read_bytes()).hexdigest()}
        self.binding = {"operator_id": "synthetic-owner", "archive_sha256": "a" * 64}

    def checkpoint(self, run):
        run.mkdir()
        state = {"id": "old-job", "bundle_sha256": self.bundle["sha256"]}
        (run / "job.json").write_text(json.dumps(state))
        (run / "upload.json").write_text(json.dumps({"id": "old-upload"}))
        return state

    def test_failed_checkpoint_retirement_only_reads_remote_and_retains_evidence(self):
        for status in ("error", "canceled", "warning"):
            with self.subTest(status=status):
                run = self.root / status
                state = self.checkpoint(run)
                client = NativeClient(status)
                result = importer._checkpoint_job(client, run, self.bundle)
                self.assertIsNone(result)
                self.assertEqual(client.calls, [("GET", "/jobs/old-job")])
                self.assertEqual(client.uploads, [])
                self.assertEqual(client.waits, [])
                self.assertFalse((run / "job.json").exists())
                self.assertFalse((run / "upload.json").exists())
                evidence = json.loads(next(run.glob("failed-job-*.json")).read_text())
                self.assertEqual(evidence["checkpoint"], state)
                self.assertEqual(evidence["job"]["status"], status)
                archived_upload = json.loads(next(run.glob("failed-upload-*.json")).read_text())
                self.assertEqual(archived_upload["id"], "old-upload")

    def test_failed_native_job_gets_fresh_upload_and_exactly_one_new_submission(self):
        run = self.root / "retry"
        self.checkpoint(run)
        client = NativeClient()
        client.listed_jobs = [{"id": "old-job", "status": "error",
                               "data": {"import_file": "fresh-upload_native.zip"}}]
        native = Mock()
        native.process.return_value = {"id": "fresh-job", "status": "pending"}
        before_submit = Mock()
        result = importer._native_job(
            client, native, self.bundle, run, None, self.binding, before_submit)
        self.assertEqual(result, {"id": "fresh-job", "status": "success"})
        native.validate.assert_called_once_with(self.bundle["path"])
        native.process.assert_called_once_with("fresh-upload_native.zip", local=False)
        before_submit.assert_called_once_with()
        self.assertEqual(len(client.uploads), 1)
        self.assertFalse(client.uploads[0]["checkpoint_existed"])
        self.assertEqual(client.uploads[0]["binding"], self.binding)
        self.assertEqual(client.waits, ["fresh-job"])
        saved = json.loads((run / "job.json").read_text())
        self.assertEqual(saved, {"id": "fresh-job", "bundle_sha256": self.bundle["sha256"]})

    def test_pending_and_success_checkpoint_reuse_exact_existing_job_without_writes(self):
        for status in ("pending", "in_progress", "success"):
            with self.subTest(status=status):
                run = self.root / status
                self.checkpoint(run)
                before = {path.name: path.read_bytes() for path in run.iterdir()}
                client, native, callback = NativeClient(status), Mock(), Mock()
                result = importer._native_job(
                    client, native, self.bundle, run, None, self.binding, callback)
                self.assertEqual(result["id"], "old-job")
                self.assertEqual(client.waits, ["old-job"])
                self.assertEqual(client.uploads, [])
                native.validate.assert_not_called()
                native.process.assert_not_called()
                callback.assert_not_called()
                after = {path.name: path.read_bytes() for path in run.iterdir()}
                self.assertEqual(after, before)

    def test_checkpoint_for_different_bundle_fails_before_remote_access(self):
        run = self.root / "different"
        self.checkpoint(run)
        changed = {**self.bundle, "sha256": "0" * 64}
        client = NativeClient()
        with self.assertRaisesRegex(MigrationError, "job_checkpoint_mismatch"):
            importer._checkpoint_job(client, run, changed)
        self.assertEqual(client.calls, [])
        self.assertTrue((run / "job.json").exists())
        self.assertTrue((run / "upload.json").exists())

    def test_uploaded_file_with_already_running_job_does_not_submit_a_duplicate(self):
        run = self.root / "adopt"
        run.mkdir()
        client, native, callback = NativeClient(), Mock(), Mock()
        client.listed_jobs = [{"id": "existing-job", "status": "pending",
                               "data": {"import_file": "fresh-upload_native.zip"}}]
        result = importer._native_job(
            client, native, self.bundle, run, None, self.binding, callback)
        self.assertEqual(result["id"], "existing-job")
        native.process.assert_not_called()
        callback.assert_not_called()
        self.assertEqual(client.waits, ["existing-job"])
        self.assertEqual(json.loads((run / "job.json").read_text())["id"], "existing-job")


if __name__ == "__main__":
    unittest.main()
