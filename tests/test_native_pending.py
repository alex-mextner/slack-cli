"""No native import starts on a destination while a job from an earlier run is still importing there."""
from unittest.mock import Mock, patch
import json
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
        self.job, self.listed = job, []

    def request(self, method, path, data=None, raw=False):
        if path.startswith("/jobs/type/"):
            self.calls.append((method, path))
            return list(self.listed)
        if path.startswith("/jobs/"):
            self.calls.append((method, path))
            if self.job is None:
                raise MigrationError("mattermost_api_error", status=404, path=path)
            return {"id": path.rsplit("/", 1)[1], **self.job}
        return super().request(method, path, data, raw)


class RetryWhileJobRuns(unittest.TestCase):
    MAPPING = {"UONE": "one", "UTWO": "two"}

    def setUp(self):
        self.fixture = test_importer.ImportTests("test_inspection_is_self_contained")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.client = Server(self.fixture.targets(), {"status": "in_progress"})
        self.state = self.fixture.root / "state"

    def run_import(self, execute, **options):
        options.setdefault("identity_map", self.MAPPING)
        with patch.object(importer, "Mattermost", return_value=self.client), \
             patch.object(importer.ImportSession, "prepare_updates"):
            return importer.import_archive(
                self.fixture.source, self.client.origin, self.client.token, execute=execute,
                state_dir=self.state, **options)

    def retry(self, digest, **options):
        with patch.object(importer, "_execute", side_effect=Passed):
            return self.run_import(True, expected_plan_digest=digest, **options)

    def first_run_leaves_a_job_running(self):
        digest = self.run_import(False)["plan_digest"]
        def execute(session, me, run, binding, binary, allow_missing):
            self.client.wait_job = Mock(side_effect=MigrationError("native_import_pending", job_id="job-1"))
            return importer._wait_with_receipt(
                self.client, "job-1", None, run, {"sha256": "b" * 64}, binding)
        with patch.object(importer, "_execute", execute):
            with self.assertRaisesRegex(MigrationError, "native_import_pending"):
                self.run_import(True, expected_plan_digest=digest)
        return digest

    def changed_plan(self):
        # Progress made meanwhile moves the plan, and with it the run directory.
        self.fixture.messages[0]["text"] = "an edit that changes the plan"
        self.fixture.write()
        return self.run_import(False)["plan_digest"]

    def test_a_retry_with_a_different_plan_refuses_while_the_job_still_runs(self):
        self.first_run_leaves_a_job_running()
        digest = self.changed_plan()
        with self.assertRaises(MigrationError) as caught:
            self.retry(digest)
        self.assertEqual((caught.exception.code, caught.exception.details["job_id"],
                          caught.exception.details["status"]),
                         ("native_import_in_progress", "job-1", "in_progress"))
        self.assertTrue(all(method == "GET" for method, _ in self.client.calls))

    def test_the_refusal_is_the_destinations_not_the_archives_or_the_operators(self):
        self.first_run_leaves_a_job_running()
        self.fixture.messages.append(dict(self.fixture.messages[0], ts="1700000500.000001"))
        self.fixture.manifest["message_count"] = 3
        self.fixture.write()
        digest = self.run_import(False)["plan_digest"]  # another archive, another SHA-256
        self.client.me = lambda: {"id": "someone-else", "username": "x", "roles": "system_admin"}
        with self.assertRaisesRegex(MigrationError, "native_import_in_progress"):
            self.retry(digest)

    def test_the_refusal_comes_before_the_plan_comparison(self):
        self.first_run_leaves_a_job_running()
        with self.assertRaisesRegex(MigrationError, "native_import_in_progress"):
            self.run_import(True, expected_plan_digest="0" * 64)

    def test_a_job_of_the_server_that_no_marker_knows_blocks_the_start_too(self):
        digest = self.run_import(False)["plan_digest"]
        self.client.listed = [{"id": "other-job", "status": "in_progress"}]
        with self.assertRaises(MigrationError) as caught:
            self.retry(digest)
        self.assertEqual((caught.exception.code, caught.exception.details),
                         ("native_import_in_progress", {"job_id": "other-job", "status": "in_progress"}))

    def test_a_queued_finished_or_failed_job_of_the_server_does_not_block(self):
        digest = self.run_import(False)["plan_digest"]
        self.client.listed = [{"id": "a", "status": "pending"}, {"id": "b", "status": "success"},
                              {"id": "c", "status": "error"}]
        with self.assertRaises(Passed):
            self.retry(digest)

    def test_the_isolated_maintenance_server_has_no_jobs_but_its_own(self):
        digest = self.run_import(False)["plan_digest"]
        self.client.native_socket = "/run/maintenance.socket"
        self.client.listed = [{"id": "stale", "status": "in_progress"}]
        with self.assertRaises(Passed):
            self.retry(digest)
        self.assertFalse([path for _, path in self.client.calls if path.startswith("/jobs/type/")])

    def test_the_job_this_run_directory_submitted_is_waited_for_not_refused(self):
        digest = self.first_run_leaves_a_job_running()
        (next(self.state.glob("*/plan.json")).parent / "job.json").write_text(
            json.dumps({"id": "job-1", "bundle_sha256": "b" * 64}))
        with self.assertRaises(Passed):
            self.retry(digest)

    def test_a_job_that_has_finished_lets_the_retry_continue_and_retires_the_marker(self):
        self.first_run_leaves_a_job_running()
        digest = self.changed_plan()
        self.client.job = {"status": "success"}
        with self.assertRaises(Passed):
            self.retry(digest)
        self.assertEqual(list(self.state.glob("pending-*.json")), [])
        self.assertEqual(len(list(self.state.glob("resolved-*.json"))), 1)

    def test_a_job_the_server_no_longer_knows_does_not_block_the_retry(self):
        self.first_run_leaves_a_job_running()
        digest = self.changed_plan()
        self.client.job = None
        with self.assertRaises(Passed):
            self.retry(digest)

    def test_without_an_earlier_job_nothing_asks_about_a_marker(self):
        digest = self.run_import(False)["plan_digest"]
        with self.assertRaises(Passed):
            self.retry(digest)
        self.assertFalse([path for _, path in self.client.calls
                          if path.startswith("/jobs/") and not path.startswith("/jobs/type/")])


if __name__ == "__main__":
    unittest.main()
