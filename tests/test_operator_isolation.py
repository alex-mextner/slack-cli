"""The worker for untrusted archive bytes is a separate process that cannot regain root.

Without root there is nothing to give up, so these tests replace the drop itself and
exercise everything around it for real: the fork, the pipe, the errors, the interrupt.
The drop is proven against a real service UID by the native CI job (native_operator.py).
"""
from __future__ import annotations

import hashlib
import io
import os
from pathlib import Path
import pkgutil
import signal
import sys
import tarfile
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

from slack_cli import import_emoji, mmctl, operator_isolation, server_import
from slack_cli.build_info import runtime_identity
from unreadable_install import drop as unreadable_drop
from slack_cli.migration_common import MigrationError
from slack_cli.operator_interrupts import Interrupted, routed
from slack_cli.operator_isolation import drop_for_good, isolated

ACCOUNT = SimpleNamespace(pw_uid=1001, pw_gid=1001)


def interrupt_on_first_event(event):
    signal.raise_signal(signal.SIGINT)  # the operator's Ctrl+C, every time anything is reported


class WorkerProcess(unittest.TestCase):
    def setUp(self):
        mark = lambda account: os.environ.update(WORKER_DROPPED="yes")
        patcher = patch.object(operator_isolation, "drop_for_good", mark)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def test_the_job_runs_in_another_process_after_the_drop_and_its_json_comes_back(self):
        result = isolated(ACCOUNT, lambda report: {
            "pid": os.getpid(), "dropped": os.environ.get("WORKER_DROPPED"),
            "path": Path("/archive"), "names": {"b", "a"}})
        self.assertNotEqual(result["pid"], os.getpid())
        self.assertEqual((result["dropped"], result["path"], result["names"]), ("yes", "/archive", ["a", "b"]))
        self.assertNotIn("WORKER_DROPPED", os.environ)

    def test_progress_is_delivered_in_this_process_and_in_order(self):
        seen, delivered_by = [], []
        def job(report):
            for number in range(3):
                report({"stage": "work", "completed": number})
            return "done"
        def sink(event):
            seen.append(event["completed"])
            delivered_by.append(os.getpid())
        self.assertEqual(isolated(ACCOUNT, job, sink), "done")
        self.assertEqual((seen, set(delivered_by)), ([0, 1, 2], {os.getpid()}))

    def test_a_failing_progress_sink_never_stops_the_job(self):
        def sink(event):
            raise BrokenPipeError("the console is gone")
        self.assertEqual(isolated(ACCOUNT, lambda report: report({"stage": "x"}) or "done", sink), "done")

    def test_a_migration_error_keeps_its_code_and_details(self):
        def job(report):
            raise MigrationError("native_import_failed", job_id="job-1", status="error")
        with self.assertRaises(MigrationError) as caught:
            isolated(ACCOUNT, job)
        self.assertEqual((caught.exception.code, caught.exception.details),
                         ("native_import_failed", {"job_id": "job-1", "status": "error"}))

    def test_ordinary_errors_keep_their_type_and_message(self):
        for error in (ValueError("malformed archive"), OSError("disk full"), PermissionError("denied"),
                      RuntimeError("synthetic")):
            def job(report, error=error):
                raise error
            with self.subTest(error=type(error).__name__):
                with self.assertRaises(type(error)) as caught:
                    isolated(ACCOUNT, job)
                self.assertEqual(str(caught.exception), str(error))

    def test_an_error_type_the_parent_does_not_know_is_named_not_imported(self):
        class Strange(Exception):
            pass
        def job(report):
            raise Strange("odd failure")
        with self.assertRaisesRegex(RuntimeError, "Strange: odd failure"):
            isolated(ACCOUNT, job)

    def test_a_worker_that_dies_without_answering_is_reported_with_its_exit_status(self):
        with self.assertRaises(MigrationError) as caught:
            isolated(ACCOUNT, lambda report: os._exit(9))
        self.assertEqual((caught.exception.code, caught.exception.details), ("isolated_worker_failed", {"exit_code": 9}))
        with self.assertRaises(MigrationError) as caught:
            isolated(ACCOUNT, lambda report: os.kill(os.getpid(), signal.SIGKILL))
        self.assertEqual(caught.exception.details, {"exit_code": -9})

    def test_the_cleanup_of_the_parents_frames_never_runs_in_the_worker(self):
        marker = self.root / "cleanups"
        for job in (lambda report: "fine", lambda report: 1 / 0):
            try:
                isolated(ACCOUNT, job)
            except RuntimeError:
                pass
            finally:
                with marker.open("a") as stream:
                    stream.write(str(os.getpid()) + "\n")
        self.assertEqual(marker.read_text().split(), [str(os.getpid())] * 2)

    def test_descriptors_the_parent_holds_are_closed_in_the_worker_only(self):
        lock = os.open(os.devnull, os.O_RDONLY)
        self.addCleanup(os.close, lock)
        def job(report):
            try:
                os.fstat(lock)
            except OSError:
                return "closed"
            return "open"
        self.assertEqual(isolated(ACCOUNT, job), "closed")
        os.fstat(lock)

    def test_the_worker_is_a_session_of_its_own(self):
        own, parents = isolated(ACCOUNT, lambda report: [os.getsid(0) == os.getpid(), os.getsid(0)])
        self.assertTrue(own)
        self.assertNotEqual(parents, os.getsid(0))

    def test_the_parents_signals_state_does_not_leak_into_the_worker_job(self):
        with routed():
            signal.raise_signal(signal.SIGINT)  # remembered here, between waits
            with self.assertRaises(Interrupted):
                isolated(ACCOUNT, lambda report: (self.root / "ran").write_text("yes"))
        self.assertFalse((self.root / "ran").exists(), "a worker was started after the operator asked to stop")


class InterruptedRun(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(operator_isolation, "drop_for_good", lambda account: None)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def interrupted(self, job, sink=interrupt_on_first_event, *, error=Interrupted):
        started = time.monotonic()
        with routed():
            with self.assertRaises(error) as caught:
                isolated(ACCOUNT, job, sink)
        self.assertLess(time.monotonic() - started, 15)
        with self.assertRaises(ChildProcessError):
            os.waitpid(-1, os.WNOHANG)  # nothing is left running, nothing is left unreaped
        return caught.exception

    def test_the_worker_is_stopped_the_same_way_so_it_cancels_its_job_first(self):
        cancelled = self.root / "cancelled"
        def job(report):
            report({"stage": "waiting"})
            try:
                time.sleep(30)
            except KeyboardInterrupt:
                cancelled.write_text("cancelled and acknowledged")  # what wait_owned_job does
                raise
        self.interrupted(job)
        self.assertEqual(cancelled.read_text(), "cancelled and acknowledged")

    def test_more_interrupts_while_it_stops_change_nothing(self):
        seen = []
        def sink(event):
            seen.append(event["stage"])
            signal.raise_signal(signal.SIGINT)
        def job(report):
            report({"stage": "waiting"})
            try:
                time.sleep(30)
            except KeyboardInterrupt:
                report({"stage": "cancelling"})
                raise
        self.interrupted(job, sink)
        self.assertIn("interrupt", seen)  # the stop was announced, whatever else came in

    def test_a_cancel_that_failed_is_reported_instead_of_the_bare_interrupt(self):
        def job(report):
            report({"stage": "waiting"})
            try:
                time.sleep(30)
            except KeyboardInterrupt:
                raise MigrationError("native_import_cancel_failed", job_id="job-1") from None
        error = self.interrupted(job, error=MigrationError)
        self.assertEqual((error.code, error.details), ("native_import_cancel_failed", {"job_id": "job-1"}))

    def test_a_worker_that_ignores_the_stop_is_killed_after_the_grace_period(self):
        def job(report):
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            report({"stage": "waiting"})
            time.sleep(30)
        with patch.object(operator_isolation, "GRACE", 1):
            self.interrupted(job)


class PrivilegeDrop(unittest.TestCase):
    def drop(self, *, resuid=(1001,) * 3, resgid=(1001,) * 3, groups=(), regain=PermissionError):
        calls = []
        record = lambda name: lambda *arguments: calls.append((name, arguments))
        def setuid(value):
            calls.append(("setuid", (value,)))
            if regain is not None:
                raise regain("denied")
        with patch.object(operator_isolation.os, "setgroups", record("setgroups")), \
             patch.object(operator_isolation.os, "setresgid", record("setresgid")), \
             patch.object(operator_isolation.os, "setresuid", record("setresuid")), \
             patch.object(operator_isolation.os, "getresuid", return_value=resuid), \
             patch.object(operator_isolation.os, "getresgid", return_value=resgid), \
             patch.object(operator_isolation.os, "getgroups", return_value=list(groups)), \
             patch.object(operator_isolation.os, "setuid", setuid):
            drop_for_good(ACCOUNT)
        return calls

    def test_groups_then_group_ids_then_every_user_id_are_replaced_and_root_is_tried_once(self):
        self.assertEqual(self.drop(), [
            ("setgroups", ([],)), ("setresgid", (1001, 1001, 1001)),
            ("setresuid", (1001, 1001, 1001)), ("setuid", (0,))])

    def test_a_drop_that_left_a_saved_id_or_a_group_behind_is_refused(self):
        for options in ({"resuid": (1001, 1001, 0)}, {"resgid": (1001, 1001, 0)}, {"groups": (0,)}):
            with self.subTest(options=options):
                with self.assertRaisesRegex(MigrationError, "privilege_drop_incomplete"):
                    self.drop(**options)

    def test_a_drop_root_can_undo_is_refused(self):
        with self.assertRaisesRegex(MigrationError, "privilege_drop_reversible"):
            self.drop(regain=None)

    def test_the_service_account_cannot_itself_be_root(self):
        for account in (SimpleNamespace(pw_uid=0, pw_gid=1001), SimpleNamespace(pw_uid=1001, pw_gid=0)):
            with self.subTest(account=account), self.assertRaisesRegex(MigrationError, "service_account_is_privileged"):
                drop_for_good(account)


class UnreadableInstall(unittest.TestCase):
    """The installation can be unreadable to the service account the worker becomes.

    The drop is replaced by one that makes importing anything not yet loaded fail, as it
    does on a server where the operator's private installation is not readable by chatapp.
    """

    def setUp(self):
        patcher = patch.object(operator_isolation, "drop_for_good", unreadable_drop)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def picture(self, image_format):
        buffer = io.BytesIO()
        Image.new("RGB" if image_format == "JPEG" else "RGBA", (4, 4), "red").save(buffer, format=image_format)
        return buffer.getvalue()

    def test_preload_has_loaded_every_module_of_the_package_and_the_lazy_standard_library(self):
        operator_isolation.preload()
        import slack_cli
        names = ["slack_cli." + row.name for row in pkgutil.iter_modules(slack_cli.__path__) if row.name != "__main__"]
        self.assertEqual([name for name in names if name not in sys.modules], [])
        for name in ("gzip", "tarfile", "zipfile", "importlib.readers", "encodings.idna", "encodings.cp437"):
            self.assertIn(name, sys.modules)

    def test_the_build_identity_is_read_before_the_drop_not_inside_the_worker(self):
        def job(report):
            with patch("slack_cli.build_info.files", side_effect=PermissionError("the install is unreadable")):
                return runtime_identity()
        self.assertEqual(isolated(ACCOUNT, job), runtime_identity())

    def test_every_accepted_image_format_decodes_without_importing_anything_new(self):
        pictures = [self.picture(name) for name in ("PNG", "GIF", "JPEG")]
        def job(report):
            for data in pictures:
                import_emoji._image(data)
            try:
                import_emoji._image(b"not an image at all")
            except MigrationError as error:
                return error.code
        self.assertEqual(isolated(ACCOUNT, job), "emoji_image_format")

    def test_the_client_download_is_unpacked_without_importing_anything_new(self):
        script = b"#!/bin/sh\necho 'Version: 12.1.1'\n"
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as bundle:
            member = tarfile.TarInfo("mmctl")
            member.size, member.mode = len(script), 0o755
            bundle.addfile(member, io.BytesIO(script))
        packed = buffer.getvalue()
        builds = {"12.1.1": {"test_platform": ("tar", hashlib.sha256(packed).hexdigest(),
                                                hashlib.sha256(script).hexdigest())}}
        workspace = self.root / "run"
        def job(report):
            return str(server_import._native_client(workspace, "12.1.1", report, None))
        with patch.object(mmctl, "BUILDS", builds), patch.object(mmctl, "host_platform", return_value="test_platform"), \
             patch.object(mmctl.urllib.request, "urlopen", side_effect=lambda url, timeout: io.BytesIO(packed)):
            installed = isolated(ACCOUNT, job)
        self.assertTrue(Path(installed).is_file())

    def test_connecting_to_a_loopback_address_needs_no_new_module(self):
        import http.client
        def job(report):
            try:
                http.client.HTTPConnection("127.0.0.1", 9, timeout=1).connect()
            except OSError as error:
                return type(error).__name__
        self.assertIn(isolated(ACCOUNT, job), {"ConnectionRefusedError", "OSError", "TimeoutError"})


if __name__ == "__main__":
    unittest.main()
