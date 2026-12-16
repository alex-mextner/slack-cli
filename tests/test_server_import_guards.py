"""The operator route never stops ChatApp under an import that is running on the live service."""
from contextlib import nullcontext
import json
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch

from identity_drop import IsolatedWorker, in_process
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
    def execute(self, jobs, preview_error=None):
        staged = SimpleNamespace(path=Path("/archive.zip"), directory=Path("/staging"), sha256="1" * 64)
        preview = {"archive_sha256": staged.sha256, "plan_digest": DIGEST, "target_version": "12.1.1",
                   "unconfirmed_identity_matches": [], "private_channel_additions": []}
        self.stop = Mock(side_effect=AssertionError("ChatApp was about to be stopped"))
        self.execution = Mock(return_value={"status": "complete"})
        with patch.object(server_import, "_runtime", return_value=Path("/runtime")), \
             patch.object(server_import, "_operator_session", return_value=nullcontext(LiveService(jobs))), \
             patch.object(server_import, "isolated", IsolatedWorker()), \
             patch.object(server_import, "_preflight", return_value=preview, side_effect=preview_error), \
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

    def test_channels_nothing_vouches_for_do_not_hide_the_job_that_is_making_them(self):
        stop = MigrationError("channel_adoption_unconfirmed", channel_ids=["a" * 26], count=1, unvouched_channels=[
            {"channel_id": "a" * 26, "name": "launch", "reason": "no recorded creator, holds no post of this archive"}])
        with self.assertRaisesRegex(MigrationError, "native_import_in_progress"):
            self.execute([{"id": "J" * 26, "status": "in_progress"}], stop)
        self.execution.assert_not_called()
        self.stop.assert_not_called()
        with self.assertRaisesRegex(MigrationError, "channel_adoption_unconfirmed"):
            self.execute([], stop)

    def test_jobs_that_ended_do_not_hold_the_operator_back(self):
        ended = [{"id": str(index) * 26, "status": status}
                 for index, status in enumerate(("success", "error", "canceled", "warning"))]
        self.assertEqual(self.execute(ended), {"status": "complete"})
        self.execution.assert_called_once()


class JobStartedDuringPreparation(unittest.TestCase):
    """Another administrator's import does not take the service lock and can start while the client is prepared."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps({"ServiceSettings": {}, "FileSettings": {}}))
        self.archive = self.root / "archive.zip"
        self.archive.write_bytes(b"archive")
        self.service = LiveService([])
        self.running = {server_import.SERVICE: True, server_import.TIMER: True}
        self.calls = []

    def systemctl(self, action, name, **options):
        self.calls.append((action, name))
        if action in ("start", "stop"):
            self.running[name] = action == "start"
        return SimpleNamespace(returncode=0, stdout="")

    def execute(self, slow_step):
        staged = SimpleNamespace(path=self.archive, directory=self.root, sha256="1" * 64)
        preview = {"archive_sha256": staged.sha256, "plan_digest": DIGEST, "target_version": "12.1.1",
                   "unconfirmed_identity_matches": [], "private_channel_additions": []}
        account = SimpleNamespace(pw_uid=os.geteuid(), pw_gid=os.getegid())
        with patch.object(server_import, "_runtime", return_value=self.root), \
             patch.object(server_import, "_operator_session", return_value=nullcontext(self.service)), \
             patch.object(server_import, "isolated", in_process), \
             patch.object(server_import, "_preflight", return_value=preview), \
             patch.object(server_import, "CONFIG", self.config), \
             patch.object(server_import, "_as_user", return_value=nullcontext()), \
             patch.object(server_import.pwd, "getpwnam", return_value=account), \
             patch.object(server_import.shutil, "disk_usage", return_value=SimpleNamespace(free=10 ** 13)), \
             patch.object(server_import, "_native_client", side_effect=slow_step), \
             patch.object(server_import, "_active", side_effect=lambda name: self.running[name]), \
             patch.object(server_import, "_systemctl", side_effect=self.systemctl), \
             patch.object(server_import, "_backup_after", return_value={"archive": "a", "snapshot": "s"}), \
             patch.object(server_import, "_server", return_value=nullcontext(self.root / "local.socket")), \
             patch.object(server_import, "import_archive", return_value={"status": "complete"}):
            return server_import._staged_import(staged, "glide-vc", True, None, None, self.root / "runs", False, None,
                                                account, expected_plan_digest=DIGEST)

    def test_a_job_that_starts_while_the_client_is_prepared_still_stops_the_operator(self):
        def slow_step(*arguments):
            self.service.jobs = [{"id": "J" * 26, "status": "in_progress"}]
            return self.root / "mmctl"

        with self.assertRaisesRegex(MigrationError, "native_import_in_progress"):
            self.execute(slow_step)
        self.assertNotIn(("stop", server_import.SERVICE), self.calls)
        self.assertTrue(self.running[server_import.SERVICE])
        self.assertTrue(self.running[server_import.TIMER])

    def test_without_a_job_the_window_opens_and_closes_as_before(self):
        self.assertEqual(self.execute(lambda *arguments: self.root / "mmctl")["status"], "complete")
        self.assertIn(("stop", server_import.SERVICE), self.calls)
        self.assertTrue(self.running[server_import.SERVICE])


if __name__ == "__main__":
    unittest.main()
