"""Regression checks for native authorization; every account and grant is synthetic."""
import base64
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from slack_cli.auth_config import provider_config, slack_manifest
from slack_cli.auth_oauth import OAuthAttempt, pkce_challenge, token_record, verify_record
from slack_cli.auth_store import ProfileStore
from slack_cli.auth_http import AuthError


class NativeLoginTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="slack-cli-auth-test-")
        self.store = ProfileStore(Path(self.tmp.name) / "profile")
        self.slack = provider_config("slack", client_id="123.456", workspace="TEXAMPLE1")
        self.mm = provider_config("mattermost", client_id="example-client", origin="https://chat.example.invalid")

    def tearDown(self):
        self.tmp.cleanup()

    def test_pkce_rfc_vector(self):
        verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
        self.assertEqual(pkce_challenge(verifier), "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM")

    def test_slack_authorize_is_public_user_only(self):
        attempt = OAuthAttempt(self.slack)
        values = parse_qs(urlsplit(attempt.url).query, keep_blank_values=True)
        self.assertEqual(values["code_challenge_method"], ["S256"])
        self.assertEqual(values["scope"], [""])
        self.assertIn("files:read", values["user_scope"][0])
        self.assertNotIn("client_secret", values)
        self.assertNotIn(attempt.verifier, attempt.url)
        self.assertEqual(values["team"], ["TEXAMPLE1"])

    def test_wrong_state_does_not_consume_attempt(self):
        attempt = OAuthAttempt(self.slack)
        with self.assertRaises(AuthError):
            attempt.claim("different", "synthetic-code")
        data = attempt.claim(attempt.state, "synthetic-code")
        self.assertEqual(data["code_verifier"], attempt.verifier)
        self.assertNotIn("client_secret", data)
        with self.assertRaises(AuthError):
            attempt.claim(attempt.state, "synthetic-code")

    def test_expired_attempt_is_rejected(self):
        attempt = OAuthAttempt(self.slack, timeout=0)
        with self.assertRaises(AuthError):
            attempt.claim(attempt.state, "synthetic-code")

    def test_mattermost_public_code_flow(self):
        attempt = OAuthAttempt(self.mm)
        values = parse_qs(urlsplit(attempt.url).query)
        self.assertEqual(values["response_type"], ["code"])
        data = attempt.claim(attempt.state, "synthetic-code")
        self.assertEqual(data["grant_type"], "authorization_code")
        self.assertEqual(data["redirect_uri"], "http://localhost:53682/oauth/mattermost/callback")
        self.assertNotIn("client_secret", data)

    def test_tokens_never_in_public_profile_status(self):
        credential = {"provider":"slack", "origin":"https://slack.com", "workspace_id":"TEXAMPLE1",
                      "user_id":"UOWNER01", "username":"Synthetic Owner", "access_token":"synthetic-access",
                      "refresh_token":"synthetic-refresh", "client_id":"123.456", "expires_at":9999999999}
        self.store.save("slack", credential)
        status = json.dumps(self.store.public_status())
        self.assertNotIn("synthetic-access", status)
        self.assertNotIn("synthetic-refresh", status)
        self.assertEqual(self.store.read("slack")["user_id"], "UOWNER01")
        self.assertEqual(self.store.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.store.root.stat().st_mode & 0o777, 0o700)

    def test_distinct_destination_origins(self):
        for origin in ["https://one.example.invalid", "https://two.example.invalid"]:
            self.store.save("mattermost", {"provider":"mattermost", "origin":origin,
                                           "user_id":origin, "access_token":"synthetic"})
        self.assertEqual(self.store.read("mattermost", origin="https://one.example.invalid")["user_id"],
                         "https://one.example.invalid")
        self.assertIsNone(self.store.read("mattermost", origin="https://three.example.invalid"))

    def test_slack_rotating_user_token_is_selected(self):
        response = {"ok":True, "authed_user":{"id":"UOWNER01", "token_type":"user",
                    "access_token":"synthetic-user", "refresh_token":"synthetic-refresh", "expires_in":43200,
                    "scope":"files:read"}, "team":{"id":"TEXAMPLE1"}}
        credential = token_record(self.slack, response)
        self.assertEqual(credential["access_token"], "synthetic-user")
        self.assertEqual(credential["refresh_token"], "synthetic-refresh")
        self.assertEqual(credential["workspace_id"], "TEXAMPLE1")

    def test_wrong_workspace_fails_before_save(self):
        response = {"ok":True, "authed_user":{"id":"UOWNER01", "token_type":"user", "access_token":"synthetic"},
                    "team":{"id":"TOTHER01"}}
        with self.assertRaises(AuthError):
            token_record(self.slack, response)

    def test_missing_granted_scope_list_is_not_assumed_authorized(self):
        credential = {"access_token":"synthetic", "workspace_id":"TEXAMPLE1", "user_id":"UOWNER01"}
        identity = {"ok":True, "team_id":"TEXAMPLE1", "user_id":"UOWNER01"}
        with self.assertRaises(AuthError):
            verify_record(self.slack, credential, transport=lambda *args, **kw: identity)

    def test_malformed_token_payload_has_safe_auth_error(self):
        with self.assertRaises(AuthError):
            token_record(self.slack, {"ok":True, "authed_user":[], "team":{"id":"TEXAMPLE1"}})

    def test_manifest_enables_loopback_pkce_without_bot(self):
        manifest = slack_manifest()
        self.assertTrue(manifest["oauth_config"]["pkce_enabled"])
        self.assertNotIn("bot", manifest["oauth_config"]["scopes"])
        self.assertIn("http://localhost:53682/oauth/slack/callback", manifest["oauth_config"]["redirect_urls"])

if __name__ == "__main__":
    unittest.main()
