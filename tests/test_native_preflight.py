"""New source posts must pass native serialization before any maintenance action."""
from contextlib import nullcontext
from types import SimpleNamespace
import hashlib
import unittest
from unittest.mock import Mock, patch

import test_importer
from identity_drop import IsolatedWorker
from slack_cli import importer, operator_isolation, server_import
from slack_cli.migration_common import MigrationError


class EmptyDestination:
    origin = "http://127.0.0.1:8065"
    token = "synthetic-only"
    native_socket = None
    local_socket = None

    def __init__(self, users):
        self.inventory = users
        self.calls = []

    def me(self):
        return {"id": "operator", "username": "operator", "roles": "system_admin"}

    def users(self):
        return self.inventory

    def request(self, method, path, data=None, raw=False):
        self.calls.append((method, path))
        if method != "GET":
            raise AssertionError("Preflight must not mutate the target")
        if path == "/teams/name/glide-vc":
            raise MigrationError("mattermost_api_error", status=404)
        if path == "/users/m1/channels":
            return []
        if path == "/jobs/type/import_process?page=0&per_page=100":
            return []
        if path == "/config/client?format=old":
            return {"Version": "12.1.1", "MaxFileSize": "52428800"}
        raise AssertionError("Unexpected preflight request: " + path)


class NativePreflightTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_importer.ImportTests("test_inspection_is_self_contained")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.config = self.fixture.root / "managed-config.json"
        self.config.write_text("{}")
        self.client = EmptyDestination(self.fixture.targets())
        self.actions = Mock(side_effect=AssertionError("Service action during preflight"))
        self.drop = IsolatedWorker()

    def preview(self, execute=False, worker=None):
        socket = SimpleNamespace(is_socket=lambda: True)
        with patch.object(server_import.os, "geteuid", return_value=0), \
             patch.object(server_import, "SOCKET", socket), \
             patch.object(server_import, "CONFIG", self.config), \
             patch.object(server_import, "_runtime", return_value=self.fixture.root), \
             patch.object(server_import, "isolated", worker or self.drop), \
             patch.object(server_import.pwd, "getpwnam", return_value=SimpleNamespace(pw_uid=1001, pw_gid=1001)), \
             patch.object(server_import, "service_lock", return_value=nullcontext(self.fixture.root)), \
             patch.object(server_import, "staged_archive", return_value=nullcontext(SimpleNamespace(
                 path=self.fixture.source, directory=self.fixture.root,
                 sha256=hashlib.sha256(self.fixture.source.read_bytes()).hexdigest()))), \
             patch.object(server_import, "_operator_session", return_value=nullcontext(self.client)), \
             patch.object(server_import, "_maintenance", self.actions), \
             patch.object(server_import, "_execute_server", self.actions), \
             patch.object(server_import, "_systemctl", self.actions), \
             patch.object(importer, "Mattermost", return_value=self.client):
            return server_import.server_import(
                self.fixture.source, execute=execute, state_dir=self.fixture.root / "state",
                expected_plan_digest="f" * 64 if execute else None)

    def assert_read_only(self):
        self.actions.assert_not_called()
        self.assertTrue(all(method == "GET" for method, _ in self.client.calls))

    def test_new_long_post_is_previewed_as_cut_before_maintenance(self):
        self.fixture.messages[0]["text"] = "x" * 16384
        self.fixture.write()
        plan = self.preview()
        self.assertEqual(plan["truncated_messages"]["count"], 1)
        self.assertGreater(plan["truncated_messages"]["omitted_characters"], 0)
        self.assert_read_only()

    def test_new_invalid_native_reaction_fails_before_maintenance(self):
        self.fixture.messages[0]["reactions"] = [
            {"name": "not/a/native/name", "count": 1, "users": ["UTWO"]}
        ]
        self.fixture.write()
        with self.assertRaisesRegex(MigrationError, "invalid_reaction_name"):
            self.preview(execute=True)
        self.assert_read_only()

    def test_valid_boundary_post_has_all_new_read_only_preview(self):
        self.fixture.messages[0]["text"] = "x" * 16383
        self.fixture.write()
        plan = self.preview()
        self.assertEqual(plan["messages_to_import"], 2)
        self.assertEqual(plan["existing_messages"], 0)
        self.assertFalse(plan["execute"])
        self.assert_read_only()

    def test_untrusted_archive_is_parsed_and_decoded_only_in_the_worker_that_gave_up_root(self):
        seen = []
        parse, decode = importer.Archive.__init__, importer.Archive.verify_assets

        def recording(label, original):
            def call(archive, *args, **kwargs):
                seen.append((label, self.drop.dropped))
                return original(archive, *args, **kwargs)
            return call

        with patch.object(importer.Archive, "__init__", recording("parse", parse)), \
             patch.object(importer.Archive, "verify_assets", recording("decode", decode)):
            self.preview()
        self.assertEqual(seen, [("parse", True), ("decode", True)])
        self.assertEqual(self.drop.accounts, [SimpleNamespace(pw_uid=1001, pw_gid=1001)])
        self.assertFalse(self.drop.dropped)

    def test_the_plan_survives_the_trip_through_a_real_worker_unchanged(self):
        in_process = self.preview()
        with patch.object(operator_isolation, "drop_for_good", lambda account: None):
            through_worker = self.preview(worker=operator_isolation.isolated)
        self.assertEqual(through_worker, in_process)


    def test_the_whole_preview_runs_in_the_worker_without_importing_anything_after_the_drop(self):
        from unreadable_install import drop
        with patch.object(operator_isolation, "drop_for_good", drop):
            plan = self.preview(worker=operator_isolation.isolated)
        self.assertEqual(plan["messages_to_import"], 2)


if __name__ == "__main__":
    unittest.main()
