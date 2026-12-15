"""A retry never starts a second import while the job an earlier wait left running still runs."""
from unittest.mock import Mock, patch
import unittest

import test_importer
from test_native_preflight import EmptyDestination
from slack_cli import importer
from slack_cli.migration_common import MigrationError


class Passed(Exception):
    """Raised by a stand-in for the native import once a run has got past the refusal."""


class Server(EmptyDestination):
    """A destination on which the job an earlier run left behind is in a chosen state."""

    def __init__(self, users, job):
        super().__init__(users)
        self.job = job

    def request(self, method, path, data=None, raw=False):
        if path.startswith("/jobs/"):
            self.calls.append((method, path))
            if self.job is None:
                raise MigrationError("mattermost_api_error", status=404, path=path)
            return {"id": path.rsplit("/", 1)[1], **self.job}
        return super().request(method, path, data, raw)


class RetryWhileJobRuns(unittest.TestCase):
    def setUp(self):
        self.fixture = test_importer.ImportTests("test_inspection_is_self_contained")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.client = Server(self.fixture.targets(), {"status": "in_progress"})
        self.mapping = None

    def run_import(self, execute, **options):
        with patch.object(importer, "Mattermost", return_value=self.client), \
             patch.object(importer.ImportSession, "prepare_updates"):
            return importer.import_archive(
                self.fixture.source, self.client.origin, self.client.token, execute=execute,
                state_dir=self.fixture.root / "state", **options)

    def first_run_leaves_a_job_running(self):
        digest = self.run_import(False)["plan_digest"]
        def execute(session, me, run, binding, binary, allow_missing):
            self.client.wait_job = Mock(side_effect=MigrationError("native_import_pending", job_id="job-1"))
            return importer._wait_with_receipt(
                self.client, "job-1", None, run, {"sha256": "b" * 64}, binding)
        with patch.object(importer, "_execute", execute):
            with self.assertRaisesRegex(MigrationError, "native_import_pending"):
                self.run_import(True, expected_plan_digest=digest, confirm_identity_matches=True)

    def change_the_plan(self):
        # Progress made meanwhile moves the plan, and with it the run directory the next
        # run works in, while the archive stays the same. Naming the authors in a reviewed
        # identity map moves the plan the same way, without touching the archive.
        before = self.run_import(False)["plan_digest"]
        self.mapping = {"UONE": "one", "UTWO": "two"}
        after = self.run_import(False, identity_map=self.mapping)["plan_digest"]
        self.assertNotEqual(before, after)
        return after

    def retry(self, digest):
        with patch.object(importer, "_execute", side_effect=Passed):
            return self.run_import(True, expected_plan_digest=digest, identity_map=self.mapping)

    def test_a_retry_with_a_different_plan_refuses_while_the_job_still_runs(self):
        self.first_run_leaves_a_job_running()
        digest = self.change_the_plan()
        with self.assertRaises(MigrationError) as caught:
            self.retry(digest)
        self.assertEqual((caught.exception.code, caught.exception.details["job_id"],
                          caught.exception.details["status"]),
                         ("native_import_in_progress", "job-1", "in_progress"))
        self.assertIn(("GET", "/jobs/job-1"), self.client.calls)
        self.assertTrue(all(method == "GET" for method, _ in self.client.calls))

    def test_the_refusal_stays_until_the_job_is_no_longer_active(self):
        self.first_run_leaves_a_job_running()
        digest = self.change_the_plan()
        for status in ("pending", "in_progress"):
            self.client.job = {"status": status}
            with self.assertRaisesRegex(MigrationError, "native_import_in_progress"):
                self.retry(digest)

    def test_a_job_that_has_finished_lets_the_retry_continue_and_retires_the_marker(self):
        self.first_run_leaves_a_job_running()
        digest = self.change_the_plan()
        self.client.job = {"status": "success"}
        with self.assertRaises(Passed):
            self.retry(digest)
        state = self.fixture.root / "state"
        self.assertEqual(list(state.glob("pending-*.json")), [])
        self.assertEqual(len(list(state.glob("resolved-*.json"))), 1)
        with self.assertRaises(Passed):  # the marker is gone, so the next run does not even ask
            calls = len(self.client.calls)
            self.retry(digest)
            self.assertEqual(len(self.client.calls), calls)

    def test_a_job_the_server_no_longer_knows_does_not_block_the_retry(self):
        self.first_run_leaves_a_job_running()
        digest = self.change_the_plan()
        self.client.job = None
        with self.assertRaises(Passed):
            self.retry(digest)

    def test_without_an_earlier_job_nothing_is_asked_about_jobs(self):
        self.mapping = {"UONE": "one", "UTWO": "two"}
        digest = self.run_import(False, identity_map=self.mapping)["plan_digest"]
        with self.assertRaises(Passed):
            self.retry(digest)
        self.assertFalse([path for _, path in self.client.calls if path.startswith("/jobs/")])


if __name__ == "__main__":
    unittest.main()
