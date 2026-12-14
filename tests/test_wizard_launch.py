"""A private file handoff keeps the local bearer out of browser process arguments."""
import contextlib
import io
from pathlib import Path
import stat
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from urllib.parse import unquote, urlsplit
from unittest.mock import patch

from slack_cli import auth, wizard
from slack_cli.auth_http import AuthError
from slack_cli.auth_store import ProfileStore
from slack_cli.wizard_http import WizardApplication, handler_for
from slack_cli.wizard_instance import existing_instance, save_instance
from slack_cli.wizard_launch import LaunchFiles


class PrivateLaunchTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="slack-cli-launch-test-")
        root = Path(self.temporary.name)
        self.app = WizardApplication(ProfileStore(root / "profiles"), job_root=root / "jobs")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(self.app))
        self.app.origin = "http://localhost:" + str(self.server.server_port)
        self.worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.worker.start()
        save_instance(self.app)
        self.record = existing_instance(self.app.store, expected_origin=self.app.origin)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.worker.join(timeout=2)
        if hasattr(self.app, "launch_files"):
            self.app.launch_files.close()
        self.temporary.cleanup()

    def assert_private_file(self, browser):
        uri = browser.call_args.args[0]
        self.assertNotIn(self.app.secret, uri)
        parts = urlsplit(uri)
        self.assertEqual(parts.scheme, "file")
        path = Path(unquote(parts.path))
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertIn(self.app.origin + "/#" + self.app.secret, path.read_text())
        self.assertIn("no-referrer", path.read_text())
        return path

    def test_second_launcher_uses_owned_private_file_and_cleans_it_at_close(self):
        with patch("slack_cli.wizard.existing_instance", return_value=self.record), patch(
                "webbrowser.open", return_value=True) as browser, patch("slack_cli.wizard.bind_server") as bind:
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(wizard.serve(store=self.app.store), 0)
        bind.assert_not_called()
        path = self.assert_private_file(browser)
        self.app.launch_files.close()
        self.assertFalse(path.exists())
        self.assertFalse(path.parent.exists())

    def test_login_reuses_same_private_handoff(self):
        with patch("slack_cli.wizard_instance.existing_instance", return_value=self.record), patch(
                "webbrowser.open", return_value=True) as browser:
            with self.assertRaisesRegex(AuthError, "already open"):
                auth._route_existing_login(self.app.store, "slack", True)
        self.assert_private_file(browser)

    def test_unused_launch_file_expires_while_the_server_stays_open(self):
        launches = LaunchFiles(lifetime=0.05)
        self.addCleanup(launches.close)
        uri = launches.create(self.app.origin + "/#" + self.app.secret)
        path = Path(unquote(urlsplit(uri).path))
        self.assertTrue(path.exists())
        timer = next(iter(launches.pending.values()))
        timer.join(timeout=2)
        self.assertFalse(path.exists())
        self.assertFalse(path.parent.exists())

    def test_no_browser_route_prints_only_private_file_path(self):
        output = io.StringIO()
        with patch("slack_cli.wizard.existing_instance", return_value=self.record), patch("webbrowser.open") as browser:
            with contextlib.redirect_stderr(output):
                wizard.serve(store=self.app.store, open_browser=False)
        browser.assert_not_called()
        self.assertNotIn(self.app.secret, output.getvalue())
        self.assertIn("file://", output.getvalue())


if __name__ == "__main__":
    unittest.main()
