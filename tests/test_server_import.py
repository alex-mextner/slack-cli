"""Independent failure-path regressions; service actions are simulated."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext, redirect_stderr
import signal
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from identity_drop import IsolatedWorker, in_process
from slack_cli import server_import as maintenance
DIGEST = "d" * 64
from slack_cli import mmctl
from slack_cli.mmctl_compat import binary_identity
from slack_cli.operator_interrupts import INTERRUPTS, Interrupted, routed
from slack_cli.run_log import RunLog


class Services:
    def __init__(self, timer=True):
        self.running = {maintenance.SERVICE: True, maintenance.TIMER: timer}
        self.calls = []

    def active(self, name):
        return self.running[name]

    def command(self, action, name, **kwargs):
        self.calls.append((action, name))
        if action in {"start", "stop"}:
            self.running[name] = action == "start"
        return SimpleNamespace(returncode=0, stdout="")


class ServerImportFailures(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.archive = self.root / "source.zip"
        self.archive.write_bytes(b"synthetic archive")
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps({"ServiceSettings": {}, "FileSettings": {}}))
        self.base = self.root / "runs"
        self.base.mkdir()
        self.account = SimpleNamespace(pw_uid=1001, pw_gid=1001)
        self.services = Services()

    def tearDown(self):
        self.temporary.cleanup()

    def restored(self):
        self.assertTrue(self.services.running[maintenance.SERVICE])
        self.assertTrue(self.services.running[maintenance.TIMER])
        self.assertIn(("start", maintenance.SERVICE), self.services.calls)

    def maintenance_context(self, progress=None):
        return maintenance._maintenance(progress)

    def patch_services(self):
        return patch.multiple(
            maintenance,
            _active=self.services.active,
            _systemctl=self.services.command,
            _backup_after=Mock(return_value={"archive": "verified-backup", "snapshot": "verified-snapshot"}),
        )

    def test_malformed_preflight_never_enters_maintenance(self):
        self.preflight(error=ValueError("malformed_source_archive"))

    def test_missing_files_preflight_never_enters_maintenance(self):
        self.preflight(preview={"conflicts": [], "missing_attachments": 1})

    def test_conflict_preflight_never_enters_maintenance(self):
        self.preflight(preview={"conflicts": [{"source": "synthetic"}], "missing_attachments": 0})

    def preflight(self, preview=None, error=None):
        source = Mock(side_effect=error, return_value=preview)
        actions = Mock(side_effect=AssertionError("maintenance reached before preflight completed"))
        with self.operator_environment(source, actions):
            with self.assertRaises(ValueError):
                maintenance.server_import(self.archive, execute=True, expected_plan_digest=DIGEST)
        actions.assert_not_called()

    @contextmanager
    def operator_environment(self, import_archive, actions, drop=None, execute_server=None):
        staged = SimpleNamespace(
            path=self.archive, directory=self.root,
            sha256=hashlib.sha256(self.archive.read_bytes()).hexdigest())
        replaced = dict(
            SOCKET=SimpleNamespace(is_socket=lambda: True), CONFIG=self.config,
            _runtime=Mock(return_value=self.root),
            isolated=drop or IsolatedWorker(),
            service_lock=Mock(return_value=nullcontext(self.root)),
            staged_archive=Mock(return_value=nullcontext(staged)),
            _operator_session=Mock(return_value=nullcontext(
                SimpleNamespace(origin="http://127.0.0.1:8065", token="synthetic", request=lambda *arguments: []))),
            import_archive=import_archive, _maintenance=actions, _systemctl=actions,
        )
        if execute_server:
            replaced["_execute_server"] = execute_server
        with patch.multiple(maintenance, **replaced), \
             patch.object(maintenance.os, "geteuid", return_value=0), \
             patch.object(maintenance.pwd, "getpwnam", return_value=self.account):
            yield

    def test_preview_runs_with_the_service_identity_and_execution_does_not_nest_it(self):
        drop, seen = IsolatedWorker(), {}
        def import_archive(archive, origin, token, **arguments):
            seen["preview"] = (drop.dropped, arguments["state_dir"])
            return {"conflicts": [], "missing_attachments": 0, "target_version": "12.1.1",
                    "plan_digest": DIGEST, "unconfirmed_identity_matches": [], "private_channel_additions": [],
                    "archive_sha256": hashlib.sha256(self.archive.read_bytes()).hexdigest()}
        def execute_server(*arguments, **options):
            seen["execution"] = drop.dropped
            return {"status": "complete"}
        actions = Mock(side_effect=AssertionError("service action outside the stubbed execution"))
        with self.operator_environment(import_archive, actions, drop, execute_server):
            maintenance.server_import(self.archive, execute=True, expected_plan_digest=DIGEST)
        self.assertEqual(seen, {"preview": (True, self.root / "preview"), "execution": False})
        self.assertEqual(drop.accounts, [self.account])

    def reviewed_preview(self, matches=(), additions=()):
        return {"conflicts": [], "missing_attachments": 0, "target_version": "12.1.1",
                "plan_digest": DIGEST, "unconfirmed_identity_matches": list(matches),
                "private_channel_additions": list(additions),
                "archive_sha256": hashlib.sha256(self.archive.read_bytes()).hexdigest()}

    def execute_approved(self, preview, **options):
        execution = Mock(return_value={"status": "complete"})
        actions = Mock(side_effect=AssertionError("service action outside the stubbed execution"))
        with self.operator_environment(Mock(return_value=preview), actions, execute_server=execution):
            try:
                return maintenance.server_import(self.archive, execute=True, **options), execution
            except ValueError:
                execution.assert_not_called()
                raise

    def test_execution_needs_the_digest_of_a_reviewed_plan_before_anything_is_staged(self):
        import_archive = Mock(side_effect=AssertionError("the archive was read without a reviewed plan"))
        actions = Mock(side_effect=AssertionError("service action without a reviewed plan"))
        with self.operator_environment(import_archive, actions):
            with self.assertRaisesRegex(ValueError, "server_import_plan_digest_required"):
                maintenance.server_import(self.archive, execute=True)
            for value in ("", "D" * 64, "d" * 63, 5):
                with self.subTest(value=value):
                    with self.assertRaisesRegex(ValueError, "invalid_plan_digest"):
                        maintenance.server_import(self.archive, execute=True, expected_plan_digest=value)
        import_archive.assert_not_called()

    def test_a_preview_alone_needs_no_digest(self):
        actions = Mock(side_effect=AssertionError("service action during preview"))
        with self.operator_environment(Mock(return_value=self.reviewed_preview()), actions):
            self.assertEqual(maintenance.server_import(self.archive)["plan_digest"], DIGEST)

    def test_a_plan_other_than_the_reviewed_one_never_reaches_maintenance(self):
        with self.assertRaisesRegex(ValueError, "import_plan_changed"):
            self.execute_approved(self.reviewed_preview(), expected_plan_digest="c" * 64)

    def approval(self, execution):
        """What the operator passed on to the run, without the guard it also carries for the moment before the stop."""
        arguments = dict(execution.call_args.kwargs)
        self.assertTrue(callable(arguments.pop("before_stop")))
        return arguments

    def test_matches_made_only_by_the_archive_email_must_be_confirmed(self):
        match = {"slack_id": "UEVIL", "username": "ceo", "email": "ceo@example.test"}
        with self.assertRaisesRegex(ValueError, "identity_match_unconfirmed"):
            self.execute_approved(self.reviewed_preview([match]), expected_plan_digest=DIGEST)
        result, execution = self.execute_approved(
            self.reviewed_preview([match]), expected_plan_digest=DIGEST, confirm_identity_matches=True)
        self.assertEqual(result, {"status": "complete"})
        self.assertEqual(self.approval(execution), {"plan_digest": DIGEST, "confirm_identity_matches": True,
                                                    "confirm_private_additions": False})

    def test_people_added_to_existing_private_channels_must_be_confirmed(self):
        added = {"channel_id": "CPRIV01", "channel_name": "launch", "target_channel_id": "c" * 26, "usernames": ["two"]}
        with self.assertRaisesRegex(ValueError, "private_channel_additions_unconfirmed"):
            self.execute_approved(self.reviewed_preview(additions=[added]), expected_plan_digest=DIGEST)
        with self.assertRaisesRegex(ValueError, "private_channel_additions_unconfirmed"):
            self.execute_approved(self.reviewed_preview(additions=[added]), expected_plan_digest=DIGEST,
                                  confirm_identity_matches=True)
        result, execution = self.execute_approved(
            self.reviewed_preview(additions=[added]), expected_plan_digest=DIGEST, confirm_private_additions=True)
        self.assertEqual(result, {"status": "complete"})
        self.assertEqual(self.approval(execution), {"plan_digest": DIGEST, "confirm_identity_matches": False,
                                                    "confirm_private_additions": True})

    def test_the_import_in_the_maintenance_window_is_bound_to_the_reviewed_plan(self):
        calls = []
        def import_archive(*arguments, **options):
            calls.append(options)
            return {"status": "complete"}
        with patch.object(maintenance, "CONFIG", self.config), patch.object(maintenance.os, "chown"), \
             patch.object(maintenance, "_as_user", return_value=nullcontext()), \
             patch.object(maintenance, "isolated", in_process), \
             patch.object(maintenance, "_native_client", return_value=self.root / "pinned-mmctl"), \
             patch.object(maintenance, "_server", return_value=nullcontext(self.root / "local.socket")), \
             patch.object(maintenance, "import_archive", import_archive), self.patch_services():
            maintenance._run(self.archive, "glide-vc", None, None, self.root, self.base, self.account,
                             False, plan_digest=DIGEST, confirm_identity_matches=True)
        self.assertEqual((calls[0]["expected_plan_digest"], calls[0]["confirm_identity_matches"]),
                         (DIGEST, True))

    def test_the_preview_and_the_window_read_the_same_record_of_earlier_runs(self):
        seen = []

        def import_archive(archive, origin, token, **options):
            seen.append((options["ledger_dir"], options["destination"]))
            return {"conflicts": [], "missing_attachments": 0, "target_version": "12.1.1", "plan_digest": DIGEST,
                    "unconfirmed_identity_matches": [], "private_channel_additions": [],
                    "archive_sha256": hashlib.sha256(self.archive.read_bytes()).hexdigest(), "status": "complete"}

        with patch.object(maintenance, "CONFIG", self.config), patch.object(maintenance.os, "chown"), \
             patch.object(maintenance, "_as_user", return_value=nullcontext()), \
             patch.object(maintenance, "isolated", in_process), \
             patch.object(maintenance, "_native_client", return_value=self.root / "pinned-mmctl"), \
             patch.object(maintenance, "_server", return_value=nullcontext(self.root / "local.socket")), \
             patch.object(maintenance, "import_archive", import_archive), self.patch_services():
            maintenance._preflight(self.archive, "glide-vc", self.root, SimpleNamespace(origin="http://127.0.0.1:8065",
                                   token="synthetic"), None, None, self.root / "preview", False, False)
            maintenance._run(self.archive, "glide-vc", None, None, self.root, self.base, self.account, False,
                             plan_digest=DIGEST)
        self.assertEqual(seen, [(maintenance.RUNS, maintenance.DESTINATION)] * 2)

    def test_missing_backup_restores_service_and_timer(self):
        with self.patch_services(), \
             patch.object(maintenance, "_backup_after", side_effect=ValueError("backup_missing")):
            with self.assertRaisesRegex(ValueError, "backup_missing"):
                with self.maintenance_context():
                    self.fail("import was allowed without a backup")
        self.restored()

    def test_inactive_backup_timer_stays_inactive(self):
        self.services = Services(timer=False)
        with self.patch_services():
            with self.maintenance_context():
                self.assertFalse(self.services.running[maintenance.SERVICE])
        self.assertTrue(self.services.running[maintenance.SERVICE])
        self.assertFalse(self.services.running[maintenance.TIMER])
        self.assertNotIn(("start", maintenance.TIMER), self.services.calls)

    def test_progress_failure_during_restore_cannot_leave_service_stopped(self):
        def progress(event):
            if event["stage"] == "restore":
                raise ValueError("log_sink_failed")
        with self.patch_services():
            with self.assertRaisesRegex(ValueError, "log_sink_failed"):
                with self.maintenance_context(progress):
                    pass
        self.restored()

    def run_error(self, error, *, child_start=False):
        server = patch.object(maintenance.subprocess, "Popen", side_effect=error) if child_start else \
                 patch.object(maintenance, "_server", return_value=nullcontext(self.root / "local.socket"))
        import_call = patch.object(maintenance, "import_archive", side_effect=error)
        with self.patch_services(), patch.object(maintenance, "CONFIG", self.config), \
             patch.object(maintenance.os, "chown"), \
             patch.object(maintenance, "_as_user", return_value=nullcontext()), \
             patch.object(maintenance, "isolated", in_process), \
             patch.object(maintenance, "_native_client", return_value=self.root / "pinned-mmctl"), \
             server, import_call:
            with self.assertRaises(type(error)):
                maintenance._run(self.archive, "glide-vc", None, None, self.root,
                                 self.base, self.account, False)
        self.restored()
        self.assertFalse(any(self.base.glob("run-*/source.zip")))
        if child_start:
            self.assertFalse(any(self.base.glob("run-*/config.json")))

    def runtime_with_unpinnable_client(self):
        upstream = self.root / "upstream"
        (upstream / "bin").mkdir(parents=True)
        (upstream / "bin/mmctl").write_text("#!/bin/sh\necho 'Version: 12.1.1'\n")
        (upstream / "bin/mmctl").chmod(0o755)
        return upstream

    def pin(self, *binaries):
        digests = sorted({hashlib.sha256(Path(binary).read_bytes()).hexdigest() for binary in binaries})
        return patch.object(mmctl, "BUILDS", {"12.1.1": {
            "platform_" + str(number): ("tar", "a" * 64, digest) for number, digest in enumerate(digests)}})

    def run_with_client_choice(self, upstream, installer, import_archive, pinned):
        with self.patch_services(), patch.object(maintenance, "CONFIG", self.config), \
             patch.object(maintenance, "_as_user", return_value=nullcontext()), \
             patch.object(maintenance, "isolated", in_process), \
             patch.object(maintenance, "_root_owned_read_only", return_value=True), \
             patch.object(maintenance, "ensure_mmctl", installer), self.pin(*pinned), \
             patch.object(maintenance, "_server", return_value=nullcontext(self.root / "local.socket")), \
             patch.object(maintenance, "import_archive", import_archive):
            return maintenance._run(self.archive, "glide-vc", None, None, upstream, self.base,
                                    self.account, False, target_version="12.1.1", plan_digest=DIGEST)

    def test_an_unpinnable_runtime_client_is_not_chosen_and_the_window_accepts_the_one_that_is(self):
        # The runtime's own client used to be chosen, and the compatibility proof refused
        # it only inside the window, after ChatApp had been stopped and backed up.
        upstream, installed = self.runtime_with_unpinnable_client(), self.root / "pinned-mmctl"
        installed.write_text("the pinned official release")
        used = []
        def import_archive(*arguments, mmctl_binary, **options):
            used.append(mmctl_binary)
            binary_identity(mmctl_binary, "12.1.1")  # what Mmctl.validate asks inside the window
            return {"status": "complete"}
        receipt = self.run_with_client_choice(upstream, Mock(return_value=installed), import_archive, (installed,))
        self.assertEqual((used, receipt["status"]), ([installed], "complete"))
        self.assertIn(("stop", maintenance.SERVICE), self.services.calls)
        self.restored()

    def test_a_client_the_proof_would_refuse_never_reaches_the_stop_path(self):
        upstream, installed = self.runtime_with_unpinnable_client(), self.root / "pinned-mmctl"
        installed.write_text("not the pinned release")
        window = Mock(side_effect=AssertionError("the window was reached"))
        with self.assertRaisesRegex(maintenance.MigrationError, "native_client_unverified"):
            self.run_with_client_choice(upstream, Mock(return_value=installed), window, ())
        self.assertEqual(self.services.calls, [])
        window.assert_not_called()

    def test_an_unavailable_client_precedes_all_service_actions(self):
        upstream = self.root / "no-runtime"
        window = Mock(side_effect=AssertionError("the window was reached"))
        with self.assertRaisesRegex(maintenance.MigrationError, "native_client_unavailable"):
            self.run_with_client_choice(upstream, Mock(side_effect=OSError("client unavailable")), window, ())
        self.assertEqual(self.services.calls, [])
        self.assertFalse(any(self.base.glob("run-*/source.zip")))

    def test_child_start_failure_restores_managed_service(self):
        self.run_error(OSError("synthetic child startup failure"), child_start=True)

    def test_native_failure_restores_managed_service(self):
        self.run_error(RuntimeError("synthetic native error"))

    def test_native_timeout_restores_managed_service(self):
        self.run_error(subprocess.TimeoutExpired("synthetic-native", timeout=1))

    def test_keyboard_interrupt_restores_managed_service(self):
        self.run_error(KeyboardInterrupt())

    @contextmanager
    def isolated_server(self, process):
        workspace = self.root / "workspace"
        workspace.mkdir(exist_ok=True)
        with patch.object(maintenance.subprocess, "Popen", return_value=process) as popen, \
             patch.object(maintenance, "_wait_ready"), \
             patch.object(maintenance, "_as_user", return_value=nullcontext()):
            with maintenance._server(self.root, {"ServiceSettings": {}, "FileSettings": {}},
                                     workspace, self.account):
                yield popen

    def test_a_second_interrupt_cannot_skip_the_kill_of_the_isolated_server(self):
        process = Mock()
        process.terminate.side_effect = lambda: signal.raise_signal(signal.SIGINT)  # the second Ctrl+C
        process.wait.side_effect = [subprocess.TimeoutExpired("mattermost", 60), None]
        with routed():
            with self.assertRaises(Interrupted):
                with self.isolated_server(process):
                    with INTERRUPTS.waiting():
                        signal.raise_signal(signal.SIGINT)  # the first one stops the import
        process.kill.assert_called_once_with()

    def test_a_failing_wait_for_the_isolated_server_still_ends_in_a_kill(self):
        process = Mock()
        process.wait.side_effect = [OSError("wait failed"), None]
        with self.isolated_server(process):
            pass
        process.kill.assert_called_once_with()

    def test_a_second_interrupt_cannot_abort_the_restore_of_the_service(self):
        sent = []
        def command(action, name, **kwargs):
            if (action, name) == ("start", maintenance.SERVICE) and not sent:
                sent.append(True)
                signal.raise_signal(signal.SIGTERM)  # the second interrupt, mid-restore
            return self.services.command(action, name, **kwargs)
        with patch.multiple(maintenance, _active=self.services.active, _systemctl=command,
                            _backup_after=Mock(return_value={})), routed():
            with self.assertRaises(Interrupted):
                with maintenance._maintenance(None):
                    with INTERRUPTS.waiting():
                        signal.raise_signal(signal.SIGINT)
        self.assertEqual(sent, [True])
        self.restored()

    def test_a_failed_start_is_retried_until_chatapp_runs(self):
        failures = [subprocess.CalledProcessError(1, "systemctl")] * 2
        def command(action, name, **kwargs):
            if (action, name) == ("start", maintenance.SERVICE) and failures:
                raise failures.pop()
            return self.services.command(action, name, **kwargs)
        with patch.multiple(maintenance, _active=self.services.active, _systemctl=command,
                            _backup_after=Mock(return_value={})), patch.object(maintenance.time, "sleep"):
            with maintenance._maintenance(None):
                pass
        self.restored()

    def test_a_service_that_never_starts_is_reported_and_the_timer_is_still_restored(self):
        def command(action, name, **kwargs):
            if (action, name) == ("start", maintenance.SERVICE):
                raise subprocess.CalledProcessError(1, "systemctl")
            return self.services.command(action, name, **kwargs)
        with patch.multiple(maintenance, _active=self.services.active, _systemctl=command,
                            _backup_after=Mock(return_value={})), patch.object(maintenance.time, "sleep"):
            with self.assertRaisesRegex(maintenance.MigrationError, "chatapp_service_restore_failed"):
                with maintenance._maintenance(None):
                    pass
        self.assertTrue(self.services.running[maintenance.TIMER])

    def test_service_actions_and_the_isolated_server_run_in_sessions_of_their_own(self):
        with patch.object(maintenance.subprocess, "run",
                          return_value=SimpleNamespace(returncode=0, stdout="")) as run:
            maintenance._systemctl("start", maintenance.SERVICE)
        self.assertTrue(run.call_args.kwargs["start_new_session"])
        process = Mock()
        with self.isolated_server(process) as popen:
            pass
        self.assertTrue(popen.call_args.kwargs["start_new_session"])

    def test_open_runlog_descriptor_survives_simulated_identity_drop(self):
        original_mkstemp = tempfile.mkstemp
        create = lambda **kwargs: original_mkstemp(dir=self.root, **kwargs)
        with patch("slack_cli.run_log.tempfile.mkstemp", side_effect=create), redirect_stderr(io.StringIO()):
            with RunLog("server-import") as log:
                os.chmod(log.path, 0)
                with patch.object(maintenance.threading, "active_count", return_value=1), \
                     patch.object(maintenance.os, "getgroups", return_value=[0]), \
                     patch.object(maintenance.os, "geteuid", return_value=0), \
                     patch.object(maintenance.os, "getegid", return_value=0), \
                     patch.object(maintenance.os, "setgroups"), \
                     patch.object(maintenance.os, "setegid"), patch.object(maintenance.os, "seteuid"):
                    with maintenance._as_user(self.account):
                        with patch("builtins.open", side_effect=PermissionError("reopen forbidden")):
                            log.progress({"stage": "import", "completed": 1, "total": 1})
                os.chmod(log.path, 0o600)
            events = [json.loads(line) for line in Path(log.path).read_text().splitlines()]
        self.assertEqual([row["stage"] for row in events], ["start", "import", "finish"])


class NativeClientDecision(unittest.TestCase):
    """The one mmctl is settled, and proven acceptable, before ChatApp is stopped."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.upstream = root / "upstream"
        (self.upstream / "bin").mkdir(parents=True)
        # The runtime builds its own mmctl, so its hash is not one of the pinned releases.
        self.runtime = self.upstream / "bin/mmctl"
        self.runtime.write_text("#!/bin/sh\necho 'Version: 12.1.1'\n")
        self.runtime.chmod(0o755)
        self.installed = root / "pinned-mmctl"
        self.installed.write_text("the pinned official release")
        self.account = SimpleNamespace(pw_uid=1001, pw_gid=1001)
        self.workspace = root / "run"

    def pinned(self, *binaries):
        digests = sorted({hashlib.sha256(Path(binary).read_bytes()).hexdigest() for binary in binaries})
        return patch.object(mmctl, "BUILDS", {"12.1.1": {
            "platform_" + str(number): ("tar", "a" * 64, digest) for number, digest in enumerate(digests)}})

    def choose(self, version="12.1.1", *, trusted=True, pinned=("installed",), download=None):
        files = {"runtime": self.runtime, "installed": self.installed}
        download = download or Mock(return_value=self.installed)
        with patch.object(maintenance, "_root_owned_read_only", return_value=trusted), \
             patch.object(maintenance, "ensure_mmctl", download), \
             self.pinned(*(files[name] for name in pinned)):
            chosen = maintenance._native_client(self.workspace, version, None, self.upstream)
        return chosen, download

    def test_a_runtime_client_that_is_the_pinned_build_is_used_without_any_download(self):
        chosen, download = self.choose(pinned=("runtime", "installed"))
        self.assertEqual(chosen, self.runtime.resolve())
        download.assert_not_called()

    def test_a_runtime_client_whose_hash_cannot_be_pinned_falls_back_to_the_pinned_download(self):
        chosen, download = self.choose()
        self.assertEqual(chosen, self.installed)
        download.assert_called_once_with("12.1.1", cache=self.workspace / "native-client", progress=None)

    def test_a_client_someone_else_could_replace_is_never_chosen(self):
        chosen, _ = self.choose(trusted=False, pinned=("runtime", "installed"))
        self.assertEqual(chosen, self.installed)

    def test_a_missing_runtime_client_falls_back(self):
        self.runtime.unlink()
        self.assertEqual(self.choose()[0], self.installed)

    def test_a_server_version_the_pins_do_not_cover_is_refused_before_downtime(self):
        for version in ("12.2.0", "v12.1.1-rc1", None):
            with self.subTest(version=version):
                with self.assertRaisesRegex(maintenance.MigrationError, "native_client_unverified"):
                    self.choose(version, pinned=("runtime", "installed"))

    def test_a_client_that_is_not_the_pinned_build_is_refused_before_downtime(self):
        with self.assertRaisesRegex(maintenance.MigrationError, "native_client_unverified"):
            self.choose(pinned=())

    def test_a_download_that_fails_is_reported_before_downtime(self):
        with self.assertRaisesRegex(maintenance.MigrationError, "native_client_unavailable"):
            self.choose(download=Mock(side_effect=OSError("offline")))

    def test_trust_means_owned_by_root_and_writable_by_nobody_else(self):
        trust = maintenance._root_owned_read_only
        self.assertTrue(trust(SimpleNamespace(st_uid=0, st_mode=0o100555)))
        for uid, mode in ((1000, 0o100555), (0, 0o100775), (0, 0o100757)):
            with self.subTest(uid=uid, mode=oct(mode)):
                self.assertFalse(trust(SimpleNamespace(st_uid=uid, st_mode=mode)))

    def test_the_run_prefers_the_runtime_client_of_its_own_upstream(self):
        with patch.object(maintenance, "_native_client", side_effect=OSError("stop here")) as chosen, \
             patch.object(maintenance, "CONFIG", self.upstream / "config.json"), \
             patch.object(maintenance, "_as_user", return_value=nullcontext()), \
             patch.object(maintenance, "isolated", in_process), \
             patch.object(maintenance.tempfile, "mkdtemp", return_value=str(self.workspace)):
            (self.upstream / "config.json").write_text("{}")
            with self.assertRaises(OSError):
                maintenance._run(self.upstream / "a.zip", "glide-vc", None, None, self.upstream,
                                 self.workspace.parent, self.account, False, target_version="12.1.1")
        self.assertEqual(chosen.call_args.args[-1], self.upstream)


class WaitOwnedJobFailures(unittest.TestCase):
    def test_interrupt_waits_for_cancellation_ack_before_propagating(self):
        self.assert_cancelled_before_raise(KeyboardInterrupt())

    def assert_cancelled_before_raise(self, failure):
        from slack_cli.importer import wait_owned_job
        events = []
        class Client:
            def wait_job(self, job_id, progress=None):
                events.append("wait")
                raise failure
            def cancel_job(self, job_id):
                events.extend(["cancel", "terminal_ack"])
                return {"id": job_id, "status": "canceled"}
        with self.assertRaises(type(failure)):
            try:
                wait_owned_job(Client(), "owned-job")
            except BaseException:
                events.append("propagated")
                raise
        self.assertEqual(events, ["wait", "cancel", "terminal_ack", "propagated"])

    def test_unacknowledged_cancellation_has_explicit_owned_job(self):
        from slack_cli.importer import wait_owned_job
        class Client:
            def wait_job(self, job_id, progress=None):
                raise KeyboardInterrupt()
            def cancel_job(self, job_id):
                raise RuntimeError("cancellation unavailable")
        with self.assertRaisesRegex(ValueError, "native_import_cancel_failed") as caught:
            wait_owned_job(Client(), "owned-job")
        self.assertEqual(caught.exception.details["job_id"], "owned-job")

    def test_completed_job_is_not_cancelled(self):
        from slack_cli.importer import wait_owned_job
        client = Mock()
        client.wait_job.return_value = {"id": "owned-job", "status": "success"}
        self.assertEqual(wait_owned_job(client, "owned-job")["status"], "success")
        client.cancel_job.assert_not_called()

    def test_native_cancel_accepts_already_completed_job(self):
        from slack_cli.mm_api import Mattermost
        client = Mattermost("https://synthetic.invalid", "synthetic-token")
        with patch.object(client, "request", return_value={"id": "owned-job", "status": "success"}) as request:
            result = client.cancel_job("owned-job")
        self.assertEqual(result["status"], "success")
        self.assertEqual([call.args[0] for call in request.call_args_list], ["GET"])


if __name__ == "__main__":
    unittest.main()
