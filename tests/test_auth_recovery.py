"""Synthetic regressions for callback races and durable rotating grants."""
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from slack_cli.auth import ensure
from slack_cli.auth_config import provider_config
from slack_cli.auth_http import AuthError
from slack_cli.auth_loopback import LoginSessions
from slack_cli.auth_oauth import OAuthAttempt, finish_attempt, refresh_record, verify_record
from slack_cli.auth_store import ProfileStore


class AuthorizationRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="slack-cli-auth-recovery-")
        self.store = ProfileStore(Path(self.tmp.name) / "profiles")
        self.config = provider_config("slack", client_id="123.456", workspace="TEXAMPLE1")

    def tearDown(self):
        self.tmp.cleanup()

    def grant(self):
        return {"ok": True, "authed_user": {
            "id": "UOWNER01", "token_type": "user", "access_token": "synthetic-new-access",
            "refresh_token": "synthetic-new-refresh", "expires_in": 43200,
            "scope": ",".join(self.config["scopes"])}, "team": {"id": "TEXAMPLE1"}}

    def identity(self):
        return {"ok": True, "team_id": "TEXAMPLE1", "user_id": "UOWNER01", "user": "synthetic"}

    def callback_transport(self, url, **_kwargs):
        return self.grant() if url == self.config["token_url"] else self.identity()

    def callback(self, sessions):
        state = sessions.attempts["slack"].state
        return sessions.callback("slack", {"state": [state], "code": ["synthetic-code"]})

    def test_non_ascii_state_is_rejected_without_consuming_request(self):
        attempt = OAuthAttempt(self.config)
        with self.assertRaises(AuthError) as error:
            attempt.claim("mismatch-\u00e9-state", "synthetic-code")
        self.assertEqual(error.exception.code, "invalid_state")
        self.assertEqual(attempt.claim(attempt.state, "synthetic-code")["code"], "synthetic-code")

    def test_callback_replay_cannot_replace_success(self):
        sessions = LoginSessions(self.store)
        sessions.begin(self.config)
        with patch("slack_cli.auth_loopback.finish_attempt", side_effect=lambda *args: finish_attempt(
                *args, transport=self.callback_transport)):
            result = self.callback(sessions)
            with self.assertRaises(AuthError):
                self.callback(sessions)
        self.assertEqual(sessions.result, result)
        self.assertIsNone(sessions.error)
        self.assertTrue(sessions.completed.is_set())

    def test_callback_replay_does_not_complete_an_inflight_exchange(self):
        sessions = LoginSessions(self.store)
        sessions.begin(self.config)
        started, release = threading.Event(), threading.Event()
        results = []

        def transport(url, **kwargs):
            if url == self.config["token_url"]:
                started.set()
                if not release.wait(5):
                    raise AssertionError("Synthetic exchange did not resume")
            return self.callback_transport(url, **kwargs)

        def callback_worker():
            try:
                results.append(self.callback(sessions))
            except Exception as exc:
                results.append(exc)

        with patch("slack_cli.auth_loopback.finish_attempt", side_effect=lambda *args: finish_attempt(
                *args, transport=transport)):
            worker = threading.Thread(target=callback_worker)
            worker.start()
            try:
                self.assertTrue(started.wait(5))
                with self.assertRaises(AuthError):
                    self.callback(sessions)
                self.assertFalse(sessions.completed.is_set())
                self.assertIsNone(sessions.error)
            finally:
                release.set()
                worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(results), 1)
        self.assertIsInstance(results[0], dict)
        self.assertIsNone(sessions.error)

    def save_expired_grant(self):
        self.store.save("slack", {
            "provider": "slack", "origin": "https://slack.com", "workspace_id": "TEXAMPLE1",
            "client_id": "123.456", "user_id": "UOWNER01", "access_token": "synthetic-old-access",
            "refresh_token": "synthetic-old-refresh", "expires_at": time.time() - 1,
            "scopes": list(self.config["scopes"])})

    def refresh_patches(self, transport):
        return (patch("slack_cli.auth.provider_config", return_value=self.config),
                patch("slack_cli.auth.refresh_record", side_effect=lambda *args, **kwargs: refresh_record(
                    *args, transport=transport, **kwargs)),
                patch("slack_cli.auth.verify_record", create=True, side_effect=lambda *args: verify_record(
                    *args, transport=transport)))

    def test_rotated_refresh_survives_failed_verification_and_resumes(self):
        self.save_expired_grant()
        exchanges, verification = [], []

        def transport(url, **kwargs):
            if url == self.config["token_url"]:
                exchanges.append(kwargs["form"]["refresh_token"])
                return self.grant()
            verification.append(kwargs["token"])
            if len(verification) == 1:
                raise AuthError("Synthetic temporary provider failure", code="network_error")
            return self.identity()

        config_patch, refresh_patch, verify_patch = self.refresh_patches(transport)
        with config_patch, refresh_patch, verify_patch:
            with self.assertRaises(AuthError):
                ensure("slack", browser=False, store=self.store)
            saved = self.store.read("slack")
            self.assertEqual(saved["refresh_token"], "synthetic-new-refresh")
            self.assertTrue(saved["verification_pending"])
            recovered = ensure("slack", browser=False, store=ProfileStore(self.store.root))
        self.assertEqual(recovered["access_token"], "synthetic-new-access")
        self.assertNotIn("verification_pending", recovered)
        self.assertEqual(exchanges, ["synthetic-old-refresh"])
        self.assertEqual(verification, ["synthetic-new-access", "synthetic-new-access"])
        self.assertNotIn("verification_pending", self.store.read("slack"))

    def test_pending_refresh_never_returns_another_users_token(self):
        self.save_expired_grant()

        def transport(url, **_kwargs):
            if url == self.config["token_url"]:
                return self.grant()
            return dict(self.identity(), user_id="UOTHER01")

        config_patch, refresh_patch, verify_patch = self.refresh_patches(transport)
        with config_patch, refresh_patch, verify_patch:
            for _ in range(2):
                with self.assertRaises(AuthError) as error:
                    ensure("slack", browser=False, store=self.store)
                self.assertEqual(error.exception.code, "wrong_user")
        self.assertEqual(self.store.read("slack")["refresh_token"], "synthetic-new-refresh")
        self.assertTrue(self.store.read("slack")["verification_pending"])


if __name__ == "__main__":
    unittest.main()
