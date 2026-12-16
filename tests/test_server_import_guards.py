"""The operator route never stops ChatApp under an import that is running on the live service."""
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from identity_drop import IsolatedWorker
from slack_cli import server_import
from slack_cli.migration_common import MigrationError

DIGEST = "d" * 64
JOBS = "/jobs/type/import_process?page=0&per_page=100"


class LiveService:
    """The public service as the operator's administrator session sees it."""

    origin, token, native_socket = "http://127.0.0.1:8065", "synthetic", None

    def __init__(self, jobs):
        self.jobs, self.calls = jobs, []

    def request(self, method, path, data=None, raw=False):
        self.calls.append((method, path))
        assert method == "GET" and path == JOBS, (method, path)
        return self.jobs


class RunningImportGuard(unittest.TestCase):
    def execute(self, jobs):
        staged = SimpleNamespace(path=Path("/archive.zip"), directory=Path("/staging"), sha256="1" * 64)
        preview = {"archive_sha256": staged.sha256, "plan_digest": DIGEST, "target_version": "12.1.1",
                   "unconfirmed_identity_matches": [], "private_channel_additions": []}
        self.stop = Mock(side_effect=AssertionError("ChatApp was about to be stopped"))
        self.execution = Mock(return_value={"status": "complete"})
        with patch.object(server_import, "_runtime", return_value=Path("/runtime")), \
             patch.object(server_import, "_operator_session", return_value=nullcontext(LiveService(jobs))), \
             patch.object(server_import, "isolated", IsolatedWorker()), \
             patch.object(server_import, "_preflight", return_value=preview), \
             patch.object(server_import, "_maintenance", self.stop), \
             patch.object(server_import, "_execute_server", self.execution):
            return server_import._staged_import(staged, "glide-vc", True, None, None, None, False, None,
                                                SimpleNamespace(), expected_plan_digest=DIGEST)

    def assert_refused(self, jobs, status):
        with self.assertRaisesRegex(MigrationError, "native_import_in_progress") as caught:
            self.execute(jobs)
        self.assertEqual((caught.exception.details["job_id"], caught.exception.details["status"]), ("J" * 26, status))
        self.execution.assert_not_called()
        self.stop.assert_not_called()

    def test_an_import_job_running_on_the_live_service_is_never_stopped_under(self):
        self.assert_refused([{"id": "J" * 26, "status": "in_progress"}], "in_progress")

    def test_a_queued_import_job_is_refused_too(self):
        self.assert_refused([{"id": "J" * 26, "status": "pending"}], "pending")

    def test_jobs_that_ended_do_not_hold_the_operator_back(self):
        ended = [{"id": str(index) * 26, "status": status}
                 for index, status in enumerate(("success", "error", "canceled", "warning"))]
        self.assertEqual(self.execute(ended), {"status": "complete"})
        self.execution.assert_called_once()


if __name__ == "__main__":
    unittest.main()
