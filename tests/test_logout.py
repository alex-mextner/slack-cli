"""CLI logout removes only the requested saved authorization and reports its result."""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from slack_cli import auth
from slack_cli.auth_config import DEFAULT_MM_ORIGIN
from slack_cli.auth_store import ProfileStore
from slack_cli.cli import main


class LogoutTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = ProfileStore(Path(temporary.name) / "profiles")

    def save(self, origin, *, provider="mattermost", workspace=None):
        profile = {"provider": provider, "origin": origin, "user_id": "synthetic-user",
                   "access_token": "synthetic-access-" + origin,
                   "refresh_token": "synthetic-refresh-" + origin}
        if workspace is not None:
            profile["workspace_id"] = workspace
        self.store.save(provider, profile)

    def invoke(self, *arguments):
        stdout, stderr = io.StringIO(), io.StringIO()
        log = MagicMock()
        log.__enter__.return_value = log
        with patch("slack_cli.auth.ProfileStore", return_value=self.store), \
             patch("slack_cli.cli.RunLog", return_value=log), \
             contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(["logout", *arguments])
        self.assertNotIn("synthetic-access", stdout.getvalue() + stderr.getvalue())
        self.assertNotIn("synthetic-refresh", stdout.getvalue() + stderr.getvalue())
        return code, stdout.getvalue(), stderr.getvalue()

    def test_explicit_server_is_canonical_and_preserves_other_profile(self):
        for supplied in ("https://chat.glide.vc/", "https://CHAT.GLIDE.VC",
                         "https://chat.glide.vc:443/"):
            with self.subTest(server=supplied):
                self.save(DEFAULT_MM_ORIGIN)
                self.save("https://other.example.invalid")
                code, output, _ = self.invoke("mattermost", "--server", supplied)
                self.assertEqual(code, 0)
                self.assertIsNone(self.store.read("mattermost", origin=DEFAULT_MM_ORIGIN))
                self.assertIsNotNone(self.store.read("mattermost", origin="https://other.example.invalid"))
                result = json.loads(output)
                self.assertEqual(result["removed_profiles"], 1)
                self.assertEqual(result["origin"], DEFAULT_MM_ORIGIN)
                self.assertNotIn("synthetic-access-" + DEFAULT_MM_ORIGIN, self.store.path.read_text())

    def test_bare_logout_disconnects_active_nondefault_server_only(self):
        self.save(DEFAULT_MM_ORIGIN)
        self.save("https://current.example.invalid")
        code, output, _ = self.invoke("mattermost")
        self.assertEqual(code, 0)
        self.assertIsNone(self.store.read("mattermost", origin="https://current.example.invalid"))
        self.assertIsNotNone(self.store.read("mattermost", origin=DEFAULT_MM_ORIGIN))
        self.assertEqual(json.loads(output)["origin"], "https://current.example.invalid")

    def test_explicit_default_server_does_not_disconnect_another_active_server(self):
        self.save(DEFAULT_MM_ORIGIN)
        self.save("https://current.example.invalid")
        code, output, _ = self.invoke("mattermost", "--server", DEFAULT_MM_ORIGIN)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)["removed_profiles"], 1)
        self.assertIsNotNone(self.store.read("mattermost", origin="https://current.example.invalid"))
        self.assertIsNone(self.store.read("mattermost", origin=DEFAULT_MM_ORIGIN))

    def test_missing_explicit_profile_reports_failure_and_preserves_credentials(self):
        self.save("https://current.example.invalid")
        before = self.store.path.read_bytes()
        code, output, error = self.invoke("mattermost", "--server", "https://absent.example.invalid")
        self.assertEqual(code, 1)
        self.assertEqual(output, "")
        self.assertIn("No saved Mattermost", error)
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_no_saved_profile_does_not_report_disconnected(self):
        code, output, error = self.invoke("mattermost")
        self.assertEqual(code, 1)
        self.assertEqual(output, "")
        self.assertIn("No saved Mattermost", error)

    def test_invalid_server_is_rejected_before_removal(self):
        self.save(DEFAULT_MM_ORIGIN)
        before = self.store.path.read_bytes()
        code, output, _ = self.invoke("mattermost", "--server", "http://chat.glide.vc")
        self.assertEqual(code, 1)
        self.assertEqual(output, "")
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_slack_logout_remains_scoped_to_selected_workspace(self):
        self.save("https://slack.com", provider="slack", workspace="TONE")
        self.save("https://slack.com", provider="slack", workspace="TTWO")
        code, output, _ = self.invoke("slack", "--workspace", "TONE")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)["removed_profiles"], 1)
        self.assertIsNone(self.store.read("slack", workspace="TONE"))
        self.assertIsNotNone(self.store.read("slack", workspace="TTWO"))

    def test_programmatic_logout_uses_same_origin_matching(self):
        self.save(DEFAULT_MM_ORIGIN)
        result = auth.logout("mattermost", origin="https://Chat.Glide.vc:443/", store=self.store)
        self.assertEqual(result["removed_profiles"], 1)
        self.assertIsNone(self.store.read("mattermost"))


if __name__ == "__main__":
    unittest.main()
