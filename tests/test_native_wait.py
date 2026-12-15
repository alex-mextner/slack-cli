"""A healthy native import is never cancelled because a wait or a console ended."""
from contextlib import contextmanager, nullcontext, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from slack_cli import cli_actions, importer, mm_api, server_import
from slack_cli.migration_common import MigrationError
from slack_cli.mm_api import Mattermost
from slack_cli.run_log import RunLog
from identity_drop import in_process
from test_native_retry import NativeClient


class Pending(Mattermost):
    """A job that stays in progress, for a wait whose clock the test drives."""

    def __init__(self, statuses, **options):
        super().__init__("http://127.0.0.1:18074", "synthetic", **options)
        self.statuses = list(statuses)

    def request(self, method, path, data=None, raw=False):
        return {"id": "job", "status": self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]}


def clock(*times):
    return patch.object(mm_api.time, "monotonic", side_effect=list(times))


class WaitDeadline(unittest.TestCase):
    def test_a_public_wait_that_runs_out_reports_the_job_that_is_still_running(self):
        client = Pending(["in_progress"])
        with clock(0, 1, 2, 4000), patch.object(mm_api.time, "sleep"):
            with self.assertRaises(MigrationError) as caught:
                client.wait_job("job")
        self.assertEqual((caught.exception.code, caught.exception.details),
                         ("native_import_pending", {"job_id": "job", "status": "in_progress"}))

    def test_the_isolated_maintenance_server_waits_far_longer(self):
        client = Pending(["in_progress", "success"], native_socket=Path("/run/maintenance.socket"))
        with clock(0, 1, 7200), patch.object(mm_api.time, "sleep"):
            self.assertEqual(client.wait_job("job")["status"], "success")

    def test_a_failing_progress_sink_cannot_stop_the_wait(self):
        sink = Mock(side_effect=BrokenPipeError("the SSH session is gone"))
        client = Pending(["in_progress", "success"])
        with clock(0, 1, 2), patch.object(mm_api.time, "sleep"):
            self.assertEqual(client.wait_job("job", sink)["status"], "success")
        sink.assert_called_once()


class OwnedJob(unittest.TestCase):
    def client(self, failure, native_socket=None):
        client = Mock(native_socket=native_socket)
        client.wait_job.side_effect = failure
        return client

    def test_a_wait_that_ran_out_never_cancels_the_job(self):
        client = self.client(MigrationError("native_import_pending", job_id="job"))
        with self.assertRaisesRegex(MigrationError, "native_import_pending"):
            importer.wait_owned_job(client, "job")
        client.cancel_job.assert_not_called()

    def test_an_interrupt_still_cancels_the_job_it_owns(self):
        client = self.client(KeyboardInterrupt())
        with self.assertRaises(KeyboardInterrupt):
            importer.wait_owned_job(client, "job")
        client.cancel_job.assert_called_once_with("job")

    def test_a_wait_that_ran_out_on_the_maintenance_server_cancels_the_job_before_it_goes(self):
        client = self.client(MigrationError("native_import_pending", job_id="job"),
                             Path("/run/maintenance.socket"))
        with self.assertRaises(MigrationError) as caught:
            importer.wait_owned_job(client, "job")
        self.assertEqual((caught.exception.code, caught.exception.details),
                         ("native_import_timed_out", {"job_id": "job", "status": "canceled"}))
        client.cancel_job.assert_called_once_with("job")

    def test_a_maintenance_job_that_cannot_be_cancelled_is_reported_as_still_running(self):
        client = self.client(MigrationError("native_import_pending", job_id="job"),
                             Path("/run/maintenance.socket"))
        client.cancel_job.side_effect = MigrationError("native_import_cancel_pending", job_id="job")
        with self.assertRaisesRegex(MigrationError, "native_import_cancel_failed"):
            importer.wait_owned_job(client, "job")

    def test_a_timed_out_maintenance_job_leaves_no_pending_receipt_to_wait_for(self):
        class Maintenance(NativeClient):
            native_socket = Path("/run/maintenance.socket")
        with tempfile.TemporaryDirectory() as temporary:
            run = Path(temporary) / "run"
            run.mkdir()
            path = Path(temporary) / "native.zip"
            path.write_bytes(b"synthetic native archive")
            bundle = {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
            client = Maintenance("pending")
            client.wait_job = Mock(side_effect=MigrationError("native_import_pending", job_id="fresh-job"))
            client.cancel_job = Mock()
            native = Mock()
            native.process.return_value = {"id": "fresh-job", "status": "pending"}
            with self.assertRaisesRegex(MigrationError, "native_import_timed_out"):
                importer._native_job(client, native, bundle, run, None, {"operator_id": "o"}, Mock())
            self.assertFalse((run / "pending.json").exists())
        client.cancel_job.assert_called_once_with("fresh-job")


class PendingReceipt(unittest.TestCase):
    def test_a_pending_job_leaves_a_receipt_that_names_it(self):
        with tempfile.TemporaryDirectory() as temporary:
            run = Path(temporary) / "run"
            run.mkdir()
            data = b"synthetic native archive"
            path = Path(temporary) / "native.zip"
            path.write_bytes(data)
            bundle = {"path": str(path), "sha256": hashlib.sha256(data).hexdigest()}
            client = NativeClient("pending")
            client.wait_job = Mock(side_effect=MigrationError("native_import_pending", job_id="fresh-job"))
            client.cancel_job = Mock(side_effect=AssertionError("a healthy job must not be cancelled"))
            native = Mock()
            native.process.return_value = {"id": "fresh-job", "status": "pending"}
            with self.assertRaises(MigrationError) as caught:
                importer._native_job(client, native, bundle, run, None, {"operator_id": "o"}, Mock())
            receipt = json.loads((run / "pending.json").read_text())
            self.assertEqual(caught.exception.details["receipt"], str(run / "pending.json"))
            self.assertEqual((receipt["job_id"], receipt["left_running"], receipt["bundle_sha256"]),
                             ("fresh-job", True, bundle["sha256"]))
            self.assertEqual(json.loads((run / "job.json").read_text())["id"], "fresh-job")


class Gone:
    """A console whose other end hung up."""

    def write(self, _text):
        raise BrokenPipeError("hung up")

    def flush(self):
        raise BrokenPipeError("hung up")


class ConsoleHangup(unittest.TestCase):
    def test_progress_and_closing_lines_never_stop_a_run_and_the_journal_stays_whole(self):
        original = tempfile.mkstemp
        with tempfile.TemporaryDirectory() as temporary:
            create = lambda **options: original(dir=temporary, **options)
            with patch("slack_cli.run_log.tempfile.mkstemp", side_effect=create), patch.object(sys, "stderr", Gone()):
                with RunLog("server-import") as log:
                    log.progress({"stage": "import", "completed": 1, "total": 2, "message": "half"})
                    log.progress({"stage": "import", "status": "done", "message": "all"})
            events = [json.loads(line)["stage"] for line in Path(log.path).read_text().splitlines()]
        self.assertEqual(events, ["start", "import", "import", "finish"])

    def test_a_receipt_printed_to_a_closed_pipe_is_not_an_error(self):
        with redirect_stdout(Gone()):
            cli_actions.output({"status": "complete"})


class FailureReceipt(unittest.TestCase):
    def test_a_run_that_did_not_finish_records_its_state_without_hiding_the_error(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "config.json"
            config.write_text("{}")
            account = SimpleNamespace(pw_uid=os.geteuid(), pw_gid=os.getegid())
            with patch.object(server_import, "CONFIG", config), \
                 patch.object(server_import, "_as_user", return_value=nullcontext()), \
                 patch.object(server_import, "isolated", in_process), \
                 patch.object(server_import, "_native_client", return_value=root / "mmctl"), \
                 patch.object(server_import, "_import_in_maintenance",
                              side_effect=MigrationError("native_import_failed", job_id="job")), \
                 patch.object(server_import, "_active", return_value=True):
                with self.assertRaisesRegex(MigrationError, "native_import_failed"):
                    server_import._run(root / "a.zip", "glide-vc", None, None, root, root / "runs", account, False)
            receipt = json.loads(next((root / "runs").glob("run-*/operator-receipt.json")).read_text())
        self.assertEqual((receipt["status"], receipt["error_code"], receipt["service_restored"]),
                         ("failed", "native_import_failed", True))

    def test_a_job_the_maintenance_server_could_not_outlive_is_named_in_the_receipt(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "config.json"
            config.write_text("{}")
            account = SimpleNamespace(pw_uid=os.geteuid(), pw_gid=os.getegid())
            timed_out = MigrationError("native_import_timed_out", job_id="job", status="canceled")
            with patch.object(server_import, "CONFIG", config), \
                 patch.object(server_import, "_as_user", return_value=nullcontext()), \
                 patch.object(server_import, "isolated", in_process), \
                 patch.object(server_import, "_native_client", return_value=root / "mmctl"), \
                 patch.object(server_import, "_import_in_maintenance", side_effect=timed_out), \
                 patch.object(server_import, "_active", return_value=True):
                with self.assertRaisesRegex(MigrationError, "native_import_timed_out"):
                    server_import._run(root / "a.zip", "glide-vc", None, None, root, root / "runs", account, False)
            receipt = json.loads(next((root / "runs").glob("run-*/operator-receipt.json")).read_text())
        self.assertEqual((receipt["error_code"], receipt["job_id"], receipt["job_state"], receipt["service_restored"]),
                         ("native_import_timed_out", "job", "canceled", True))


if __name__ == "__main__":
    unittest.main()
