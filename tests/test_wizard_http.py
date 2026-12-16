"""End-to-end HTTP surface checks using synthetic local sessions only."""
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer

from slack_cli.auth_store import ProfileStore
from slack_cli.wizard_http import WizardApplication, handler_for


class WizardHTTPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="slack-cli-wizard-test-")
        root = Path(self.tmp.name)
        self.app = WizardApplication(ProfileStore(root / "profiles"), job_root=root / "jobs")
        self.server = ThreadingHTTPServer(("127.0.0.1",0), handler_for(self.app))
        self.port = self.server.server_address[1]
        self.app.origin = f"http://localhost:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.app.launch_files.close()
        self.tmp.cleanup()

    def request(self, path, *, method="GET", headers=None, body=None):
        conn = http.client.HTTPConnection("127.0.0.1",self.port)
        common = {"Host":f"localhost:{self.port}"}
        common.update(headers or {})
        conn.request(method,path,body=body,headers=common)
        response=conn.getresponse()
        result=(response.status,dict(response.getheaders()),response.read())
        conn.close()
        return result

    def authenticated(self):
        return {"Authorization":"Bearer "+self.app.secret,
                "Origin":self.app.origin,"Content-Type":"application/json"}

    def test_static_assets_have_csp_without_profile_secret(self):
        status,headers,body=self.request("/")
        self.assertEqual(status,200)
        self.assertIn("frame-ancestors 'none'",headers["Content-Security-Policy"])
        self.assertNotIn(self.app.secret.encode(),body)
        self.assertIn(b"/app.js",body)

    def test_local_status_requires_session(self):
        self.assertEqual(self.request("/api/status")[0],403)
        status,_,body=self.request("/api/status",headers=self.authenticated())
        self.assertEqual(status,200)
        self.assertIn("profiles",json.loads(body))

    def test_state_never_serializes_provider_tokens(self):
        self.app.store.save("slack",{"provider":"slack","origin":"https://slack.com",
            "workspace_id":"TEXAMPLE1","user_id":"UOWNER01","access_token":"synthetic-private-token",
            "refresh_token":"synthetic-private-refresh"})
        _,_,body=self.request("/api/status",headers=self.authenticated())
        self.assertNotIn(b"synthetic-private",body)

    def test_bad_host_and_cross_origin_rejected(self):
        self.assertEqual(self.request("/",headers={"Host":"evil.example"})[0],403)
        headers=dict(self.authenticated(),Origin="https://evil.example")
        self.assertEqual(self.request("/api/logout",method="POST",headers=headers,
                                     body=json.dumps({"provider":"slack"}))[0],403)

    def test_private_launch_creation_requires_same_origin_bearer(self):
        self.assertEqual(self.request("/api/launch", method="POST", body="{}")[0], 403)
        headers = dict(self.authenticated(), Origin="https://elsewhere.example")
        self.assertEqual(self.request("/api/launch", method="POST", body="{}", headers=headers)[0], 403)
        status, _, body = self.request("/api/launch", method="POST", body="{}", headers=self.authenticated())
        self.assertEqual(status, 200)
        self.assertNotIn(self.app.secret.encode(), body)
        self.assertTrue(json.loads(body)["launch_uri"].startswith("file:///"))

    def test_path_traversal_not_served(self):
        self.assertEqual(self.request("/../profiles/profiles.json")[0],404)

    def test_cancel_without_active_job_reports_safe_error(self):
        status,_,body=self.request("/api/cancel",method="POST",headers=self.authenticated(),body="{}")
        self.assertEqual(status,400)
        self.assertIn("error",json.loads(body))

    def test_non_ascii_authorization_is_refused_instead_of_dropping_the_connection(self):
        # http.server decodes header bytes as Latin-1, so a non-ASCII value reaches the check.
        spoofed = {"Authorization": "Bearer \u00e9\u00e8", "Origin": self.app.origin,
                   "Content-Type": "application/json"}
        self.assertEqual(self.request("/api/status", headers=spoofed)[0], 403)
        self.assertEqual(self.request("/api/logout", method="POST", headers=spoofed,
                                      body=json.dumps({"provider": "slack"}))[0], 403)
        self.assertEqual(self.request("/api/status", headers=self.authenticated())[0], 200)

if __name__ == "__main__":
    unittest.main()
