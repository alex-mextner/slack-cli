"""Loopback callback, authentication refresh and browser API boundary checks."""
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from slack_cli.auth_config import provider_config
from slack_cli.auth_http import AuthError
from slack_cli.auth_store import ProfileStore
from slack_cli.auth import ensure
from slack_cli.auth_loopback import LoginSessions
from slack_cli.wizard_security import authorized_request


class BrowserFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="slack-cli-browser-test-")
        self.store = ProfileStore(Path(self.tmp.name) / "profiles")
        self.config = provider_config("slack", client_id="123.456", workspace="TEXAMPLE1")

    def tearDown(self):
        self.tmp.cleanup()

    def test_login_consumes_callback_and_saves_verified_identity(self):
        sessions = LoginSessions(self.store)
        sessions.begin(self.config)
        attempt = sessions.attempts["slack"]
        scopes = ",".join(self.config["scopes"])
        def transport(url, **kwargs):
            if url.endswith("oauth.v2.access"):
                return {"ok":True,"authed_user":{"id":"UOWNER01","token_type":"user",
                        "access_token":"synthetic-access","refresh_token":"synthetic-refresh",
                        "expires_in":43200,"scope":scopes},"team":{"id":"TEXAMPLE1"}}
            return {"ok":True,"user_id":"UOWNER01","team_id":"TEXAMPLE1","user":"synthetic",
                    "team":"Example","url":"https://example.slack.com/"}
        with patch("slack_cli.auth_loopback.finish_attempt", wraps=__import__(
                "slack_cli.auth_oauth", fromlist=["finish_attempt"]).finish_attempt) as finish:
            from slack_cli.auth_oauth import finish_attempt
            finish.side_effect = lambda *args, **kw: finish_attempt(*args, **kw, transport=transport)
            result = sessions.callback("slack", {"state":[attempt.state],"code":["synthetic-code"]})
        self.assertEqual(result["user_id"], "UOWNER01")
        self.assertEqual(self.store.read("slack")["workspace_id"], "TEXAMPLE1")
        with self.assertRaises(AuthError):
            sessions.callback("slack", {"state":[attempt.state],"code":["synthetic-code"]})

    def test_duplicate_callback_parameter_rejected(self):
        sessions = LoginSessions(self.store)
        sessions.begin(self.config)
        state = sessions.attempts["slack"].state
        with self.assertRaises(AuthError):
            sessions.callback("slack", {"state":[state,state],"code":["synthetic-code"]})
        self.assertIsNone(self.store.read("slack"))

    def test_expired_slack_refresh_replaces_old_token(self):
        old = {"provider":"slack","origin":"https://slack.com","workspace_id":"TEXAMPLE1",
               "user_id":"UOWNER01","access_token":"old-synthetic","refresh_token":"old-refresh",
               "expires_at":time.time()-1,"client_id":"123.456"}
        self.store.save("slack", old)
        renewed = dict(old, access_token="new-synthetic", refresh_token="new-refresh",
                       expires_at=time.time()+3600)
        with patch("slack_cli.auth.provider_config", return_value=self.config), patch(
                "slack_cli.auth.refresh_record", return_value=renewed) as refresh:
            actual = ensure("slack", workspace="TEXAMPLE1", browser=False, store=self.store)
        self.assertEqual(actual["access_token"], "new-synthetic")
        self.assertEqual(self.store.read("slack")["refresh_token"], "new-refresh")
        refresh.assert_called_once()

    def test_mattermost_expiry_requires_browser_without_refresh_attempt(self):
        record = {"provider":"mattermost","origin":"https://chat.example.invalid",
                  "user_id":"owner","access_token":"old-synthetic","expires_at":time.time()-1,
                  "client_id":"public-app"}
        self.store.save("mattermost", record)
        with self.assertRaises(AuthError):
            ensure("mattermost", origin=record["origin"], browser=False, store=self.store)

    def test_local_api_rejects_cross_origin_even_with_token(self):
        expected = "http://localhost:53682"
        headers = {"Host":"localhost:53682","Origin":"https://evil.example",
                   "Authorization":"Bearer local-synthetic","Content-Type":"application/json"}
        self.assertFalse(authorized_request(headers, "local-synthetic", expected, mutation=True))
        headers["Origin"] = expected
        self.assertTrue(authorized_request(headers, "local-synthetic", expected, mutation=True))
        headers["Host"] = "evil.example"
        self.assertFalse(authorized_request(headers, "local-synthetic", expected, mutation=True))

    def test_local_api_requires_bearer_on_read_and_write(self):
        headers = {"Host":"localhost:53682","Origin":"http://localhost:53682",
                   "Content-Type":"application/json"}
        self.assertFalse(authorized_request(headers,"local-synthetic","http://localhost:53682",mutation=False))
        self.assertFalse(authorized_request(headers,"local-synthetic","http://localhost:53682",mutation=True))

if __name__ == "__main__":
    unittest.main()
