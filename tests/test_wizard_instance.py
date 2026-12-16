"""Owned wizard discovery uses a real authenticated loopback health request."""
import contextlib
import io
from pathlib import Path
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import patch

from slack_cli.auth_store import ProfileStore
from slack_cli.wizard_http import WizardApplication,handler_for
from slack_cli.wizard_instance import save_instance,existing_instance,remove_instance
from slack_cli import wizard


class ExistingWizardTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="slack-cli-instance-test-")
        root=Path(self.tmp.name)
        self.app=WizardApplication(ProfileStore(root/"profiles"),job_root=root/"jobs")
        self.server=ThreadingHTTPServer(("127.0.0.1",0),handler_for(self.app))
        self.app.origin="http://localhost:"+str(self.server.server_address[1])
        self.worker=threading.Thread(target=self.server.serve_forever,daemon=True)
        self.worker.start()
        save_instance(self.app)

    def tearDown(self):
        self.server.shutdown();self.server.server_close();self.worker.join(timeout=2)
        self.app.launch_files.close()
        self.tmp.cleanup()

    def test_authenticated_health_confirms_owned_instance(self):
        record=existing_instance(self.app.store,expected_origin=self.app.origin)
        self.assertIsNotNone(record)
        self.assertEqual(record["nonce"],self.app.instance_nonce)

    def test_new_launcher_reopens_without_binding_second_server(self):
        record={"origin":self.app.origin,"session_secret":self.app.secret}
        with patch("slack_cli.wizard.existing_instance",return_value=record), patch(
                "slack_cli.wizard.webbrowser.open",return_value=True) as browser, patch(
                "slack_cli.wizard.bind_server") as bind:
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(wizard.serve(store=self.app.store),0)
        browser.assert_called_once()
        bind.assert_not_called()

    def test_wrong_nonce_from_listener_is_never_reused(self):
        actual={"pid":123,"nonce":"wrong"}
        self.assertIsNone(existing_instance(self.app.store,expected_origin=self.app.origin,probe=lambda _:actual))

    def test_non_ascii_nonce_from_listener_is_a_mismatch_not_a_crash(self):
        record=existing_instance(self.app.store,expected_origin=self.app.origin)
        actual={key:record[key] for key in ("pid","process_start","profile_root")}
        actual["nonce"]="caf\u00e9"
        self.assertIsNone(existing_instance(self.app.store,expected_origin=self.app.origin,probe=lambda _:actual))

    def test_changed_process_identity_is_not_probed(self):
        with patch("slack_cli.wizard_instance.process_identity",return_value="different"), patch(
                "slack_cli.wizard_instance.probe_instance") as probe:
            self.assertIsNone(existing_instance(self.app.store,expected_origin=self.app.origin,probe=probe))
            probe.assert_not_called()

    def test_publicly_readable_record_is_rejected(self):
        (self.app.store.root/"wizard-instance.json").chmod(0o644)
        self.assertIsNone(existing_instance(self.app.store,expected_origin=self.app.origin))

    def test_only_owner_removes_its_record(self):
        self.app.instance_nonce="newer-instance"+"a"*32
        remove_instance(self.app)
        self.assertTrue((self.app.store.root/"wizard-instance.json").exists())

if __name__=="__main__":
    unittest.main()
