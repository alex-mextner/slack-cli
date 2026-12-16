"""Root staging and service-owned working files use separate trust boundaries."""
from contextlib import contextmanager, nullcontext
import hashlib
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from identity_drop import IsolatedWorker, in_process
from slack_cli import server_import
from slack_cli.migration_common import MigrationError


class OperatorStagingTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source = self.root / "source.zip"
        self.source.write_bytes(b"original synthetic archive")
        self.account = SimpleNamespace(pw_uid=os.geteuid(), pw_gid=os.getegid())

    def test_staged_bytes_survive_original_path_replacement_and_are_read_only(self):
        from slack_cli import operator_staging
        with patch.object(operator_staging, "RUNTIME", self.root / "runtime"):
            with operator_staging.service_lock() as runtime:
                with operator_staging.staged_archive(self.source, self.account, runtime) as staged:
                    original = self.source.read_bytes()
                    self.source.unlink()
                    self.source.write_bytes(b"different replacement")
                    self.assertEqual(staged.path.read_bytes(), original)
                    self.assertEqual(staged.sha256, hashlib.sha256(original).hexdigest())
                    self.assertEqual(staged.path.stat().st_mode & 0o777, 0o440)
                    self.assertEqual(staged.path.parent.stat().st_mode & 0o777, 0o710)
                    directory = staged.directory
                self.assertFalse(directory.exists())

    def test_preview_scratch_belongs_to_the_service_account_inside_the_read_only_stage(self):
        from slack_cli import operator_staging
        with patch.object(operator_staging, "RUNTIME", self.root / "runtime"):
            with operator_staging.service_lock() as runtime:
                with operator_staging.staged_archive(self.source, self.account, runtime) as staged:
                    scratch = staged.directory / operator_staging.PREVIEW
                    status = scratch.stat()
                    self.assertTrue(scratch.is_dir() and not scratch.is_symlink())
                    self.assertEqual((status.st_uid, status.st_gid), (self.account.pw_uid, self.account.pw_gid))
                    self.assertEqual(status.st_mode & 0o777, 0o700)
                    self.assertEqual(staged.directory.stat().st_mode & 0o777, 0o710)

    def test_global_lock_contends_independently_of_destination_state_directories(self):
        from slack_cli import operator_staging
        with patch.object(operator_staging, "RUNTIME", self.root / "runtime"):
            with operator_staging.service_lock():
                with self.assertRaisesRegex(MigrationError, "server_import_busy"):
                    with operator_staging.service_lock():
                        self.fail("A second maintenance operation acquired the same service")
            with operator_staging.service_lock():
                pass

    def test_lock_release_preserves_failure_from_body(self):
        from slack_cli import operator_staging
        with patch.object(operator_staging, "RUNTIME", self.root / "runtime"):
            with self.assertRaisesRegex(BlockingIOError, "body failure"):
                with operator_staging.service_lock():
                    raise BlockingIOError("body failure")
            with operator_staging.service_lock():
                pass

    def test_runtime_and_lock_links_are_rejected_without_touching_target(self):
        from slack_cli import operator_staging
        target = self.root / "unrelated"
        target.write_bytes(b"unchanged")
        runtime = self.root / "runtime"
        runtime.mkdir(mode=0o711)
        (runtime / "chatapp-import.lock").symlink_to(target)
        with patch.object(operator_staging, "RUNTIME", runtime):
            with self.assertRaises((OSError, MigrationError)):
                with operator_staging.service_lock():
                    self.fail("A lock link was accepted")
        self.assertEqual(target.read_bytes(), b"unchanged")
        (runtime / "chatapp-import.lock").unlink()
        runtime.rmdir()
        runtime.symlink_to(self.root, target_is_directory=True)
        with patch.object(operator_staging, "RUNTIME", runtime):
            with self.assertRaises((OSError, MigrationError)):
                with operator_staging.service_lock():
                    self.fail("A runtime directory link was accepted")

    def test_source_links_are_rejected_and_partial_stage_is_removed(self):
        from slack_cli import operator_staging
        link = self.root / "archive-link"
        link.symlink_to(self.source)
        with patch.object(operator_staging, "RUNTIME", self.root / "runtime"):
            with operator_staging.service_lock() as runtime:
                with self.assertRaises((OSError, MigrationError)):
                    with operator_staging.staged_archive(link, self.account, runtime):
                        self.fail("An unbound source link was accepted")
                self.assertEqual(list(runtime.glob("archive-*")), [])


    def test_execution_uses_same_snapshot_and_mapping_as_preflight(self):
        from slack_cli import operator_staging
        original = self.source.read_bytes()
        identities = self.root / "identities.json"
        identities.write_text('{"UONE":"original-user"}')
        config = self.root / "config.json"
        config.write_text("{}")
        client = SimpleNamespace(origin="https://synthetic.invalid", token="synthetic-token",
                                 request=lambda *arguments: [])
        drop = IsolatedWorker()
        def preview(archive, team, upstream, api, progress, mapping, state, execute, missing):
            self.assertTrue(drop.dropped)
            self.assertEqual(Path(archive).read_bytes(), original)
            self.source.unlink()
            self.source.write_bytes(b"replacement after preview")
            identities.write_text('{"UONE":"changed-user"}')
            return {"archive_sha256": hashlib.sha256(original).hexdigest(), "target_version":"12.1.1",
                    "plan_digest": "e" * 64, "unconfirmed_identity_matches": [],
                    "private_channel_additions": [], "adoption_candidates": []}
        def execute(archive, team, upstream, api, progress, mapping, state, missing, version, **approval):
            self.assertFalse(drop.dropped)
            self.assertEqual(Path(archive).read_bytes(), original)
            self.assertEqual(mapping, {"UONE":"original-user"})
            self.assertNotEqual(Path(archive), self.source)
            return {"status":"complete"}
        root_identity = SimpleNamespace(name="posix", geteuid=lambda: 0)
        with patch.object(operator_staging, "RUNTIME", self.root / "runtime"), \
             patch.object(server_import, "os", root_identity), \
             patch.object(server_import, "SOCKET", SimpleNamespace(is_socket=lambda: True)), \
             patch.object(server_import, "CONFIG", config), \
             patch.object(server_import.pwd, "getpwnam", return_value=self.account), \
             patch.object(server_import, "_runtime", return_value=self.root), \
             patch.object(server_import, "isolated", drop), \
             patch.object(server_import, "_operator_session", return_value=nullcontext(client)), \
             patch.object(server_import, "_preflight", side_effect=preview), \
             patch.object(server_import, "_execute_server", side_effect=execute):
            self.assertEqual(server_import.server_import(self.source, execute=True, identity_map=identities,
                             expected_plan_digest="e" * 64)["status"], "complete")
        self.assertEqual(list((self.root / "runtime").glob("archive-*")), [])

    def test_legacy_list_identity_map_remains_supported_and_is_copied(self):
        mapping = [{"slack_user_id":"UONE", "target_username":"existing-user"}]
        source = self.root / "legacy-identities.json"
        source.write_text(json.dumps(mapping))
        self.assertEqual(server_import._identity_mapping(source), mapping)
        copied = server_import._identity_mapping(mapping)
        mapping[0]["target_username"] = "later-change"
        self.assertEqual(copied[0]["target_username"], "existing-user")

    def test_changed_preflight_digest_cannot_reach_execution(self):
        staged = SimpleNamespace(path=self.source, directory=self.root, sha256="1" * 64)
        client = SimpleNamespace(origin="https://synthetic.invalid", token="synthetic")
        with patch.object(server_import, "_runtime", return_value=self.root), \
             patch.object(server_import, "_operator_session", return_value=nullcontext(client)), \
             patch.object(server_import, "isolated", IsolatedWorker()), \
             patch.object(server_import, "_preflight", return_value={"archive_sha256":"2" * 64}), \
             patch.object(server_import, "_execute_server") as execute:
            with self.assertRaisesRegex(MigrationError, "operator_archive_changed"):
                server_import._staged_import(staged, "glide-vc", True, None, None, None, False, None,
                                             self.account)
        execute.assert_not_called()


class ServiceFileIdentityTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps({"ServiceSettings": {}, "FileSettings": {}}))
        self.source = self.root / "source.zip"
        self.source.write_bytes(b"synthetic archive")
        self.base = self.root / "runs"
        self.base.mkdir()
        self.account = SimpleNamespace(pw_uid=os.geteuid(), pw_gid=os.getegid())
        self.service_identity = False

    @contextmanager
    def as_service(self, account):
        old = self.service_identity
        self.service_identity = True
        try:
            yield
        finally:
            self.service_identity = old

    def run_import(self):
        with patch.object(server_import, "CONFIG", self.config), \
             patch.object(server_import, "_as_user", self.as_service), \
             patch.object(server_import, "_native_client", return_value=self.root / "mmctl"), \
             patch.object(server_import, "isolated", in_process), \
             patch.object(server_import, "_maintenance", return_value=nullcontext({})), \
             patch.object(server_import, "_server", return_value=nullcontext(self.root / "local.socket")), \
             patch.object(server_import, "import_archive", return_value={"status": "complete"}), \
             patch.object(server_import, "_active", return_value=True):
            return server_import._run(self.source, "glide-vc", None, None, self.root,
                                      self.base, self.account, False, target_version="12.1.1")

    def test_workspace_is_created_with_service_identity_and_source_is_not_copied(self):
        original = tempfile.mkdtemp
        def create(**kwargs):
            self.assertTrue(self.service_identity)
            return original(**kwargs)
        with patch.object(server_import.tempfile, "mkdtemp", side_effect=create), \
             patch.object(server_import.shutil, "copyfile") as copy:
            self.run_import()
        copy.assert_not_called()
        self.assertTrue(self.source.exists())

    def test_receipt_in_service_workspace_is_written_with_service_identity(self):
        original = server_import.save_json
        def save(path, value):
            self.assertTrue(self.service_identity)
            return original(path, value)
        with patch.object(server_import, "save_json", side_effect=save):
            self.run_import()

    def test_server_config_and_log_are_created_as_service_user(self):
        workspace = self.root / "work"
        workspace.mkdir()
        original = server_import.save_json
        def save(path, value):
            self.assertTrue(self.service_identity)
            return original(path, value)
        process = Mock()
        with patch.object(server_import, "_as_user", self.as_service), \
             patch.object(server_import, "save_json", side_effect=save), \
             patch.object(server_import, "_wait_ready"), \
             patch.object(server_import.subprocess, "Popen", return_value=process):
            with server_import._server(self.root, json.loads(self.config.read_text()), workspace, self.account):
                self.assertTrue((workspace / "config.json").is_file())
        self.assertFalse((workspace / "config.json").exists())
        self.assertEqual((workspace / "server.log").stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
