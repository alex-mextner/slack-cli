"""A background status refresh must preserve feedback from a user action."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
import json
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile
import threading
import unittest

ASSETS = files("slack_cli").joinpath("assets")


class NoticeFixture(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), NoticeHandler)
        self.changed = threading.Condition()
        self.status_reads = 0
        self.configured_at = None
        self.job_override = {}

    def status(self):
        with self.changed:
            self.status_reads += 1
            count = self.status_reads
            self.changed.notify_all()
        job = {"status": "preview", "summary": {"messages": 2, "conversations": 1, "unavailable": 1},
               "progress": {"message": "Fixture poll " + str(count)},
               "result": {"conflicts": ["synthetic source change"], "plan_digest": "fixture"},
               "events": [{"stage": "preview", "message": "Fixture poll " + str(count)}]}
        job.update(self.job_override)
        return {
            "applications": {"slack": {"ready": True, "client_id": "123.456"},
                             "mattermost": {"ready": True, "client_id": "fixture"}},
            "profiles": [], "login_error": "Synthetic previous login failure",
            "parameters": {"scope": "dm", "workspace": "TFIXTURE", "server_url": "https://mm.example.test",
                           "team": "fixture", "output": "/tmp/fixture.zip", "archive": "/tmp/source.zip"},
            "job": job,
        }


class NoticeHandler(BaseHTTPRequestHandler):
    def _send(self, data, content_type):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/api/status":
            value = self.server.status()
        elif self.path == "/api/setup":
            value = {"slack_registration_url": "https://example.test/slack",
                     "mattermost_registration_url": "https://example.test/mm",
                     "mattermost_application": {}}
        elif self.path in {"/", "/app.js", "/style.css"}:
            name = "index.html" if self.path == "/" else self.path[1:]
            kind = {"index.html": "text/html", "app.js": "text/javascript", "style.css": "text/css"}[name]
            self._send(ASSETS.joinpath(name).read_bytes(), kind + "; charset=utf-8")
            return
        else:
            self.send_error(404)
            return
        self._send(json.dumps(value).encode(), "application/json")

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        if self.path != "/api/configure":
            self.send_error(404)
            return
        with self.server.changed:
            self.server.configured_at = self.server.status_reads
            self.server.changed.notify_all()
        self._send(b"{}", "application/json")

    def log_message(self, *_args):
        pass


@unittest.skipUnless(shutil.which("agent-browser"), "The optional native browser test helper is not installed")
class WizardNoticeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="slack-cli-ui-notices-")
        self.addCleanup(self.temporary.cleanup)
        self.session_file = Path(self.temporary.name) / "owned-browser-session"
        self.session_file.write_text("slack-notice-" + secrets.token_hex(8))
        self.session_file.chmod(0o600)
        self.fixture = NoticeFixture()
        self.worker = threading.Thread(target=self.fixture.serve_forever, daemon=True)
        self.worker.start()
        self.addCleanup(self._close)
        self.browser("open", "http://127.0.0.1:" + str(self.fixture.server_port) + "/#synthetic-session")
        self.browser("wait", "--fn", 'document.getElementById("events").textContent.includes("Fixture poll ")')

    def _close(self):
        try:
            self.browser("close")
        finally:
            self.fixture.shutdown()
            self.fixture.server_close()
            self.worker.join(timeout=2)

    def browser(self, *arguments):
        session = self.session_file.read_text().strip()
        result = subprocess.run(
            ["agent-browser", "--session", session, *arguments],
            capture_output=True, text=True, timeout=35,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout.strip()

    def test_recurring_warnings_do_not_replace_action_feedback(self):
        self.browser("click", "#setup-panel > summary")
        self.browser("wait", "#slack-client-id")
        self.browser("fill", "#slack-client-id", "123.456")
        self.browser("click", "#slack-configure")
        with self.fixture.changed:
            ready = self.fixture.changed.wait_for(
                lambda: self.fixture.configured_at is not None
                and self.fixture.status_reads >= self.fixture.configured_at + 2,
                timeout=7,
            )
            target_poll = self.fixture.status_reads
        self.assertTrue(ready, "The real background polling did not run after the user action")
        expression = ('Number(document.getElementById("events").textContent'
                      '.match(/Fixture poll (\\d+)/)[1]) >= ' + str(target_poll))
        self.browser("wait", "--fn", expression)
        feedback = self.browser("get", "text", "#flash")
        self.assertIn("Application saved.", feedback)
        self.assertIn("Files unavailable in Slack: 1", self.browser("get", "text", "#archive-warning"))
        self.assertIn("Changes", self.browser("get", "text", "#preview-warning"))
        self.assertEqual(self.browser("get", "text", "#login-error"), "Synthetic previous login failure")


    def test_terminal_states_do_not_replay_stale_active_progress(self):
        cases = [
            ("preview", "preview", "Migration ready for review"),
            ("completed", "exported", "Archive ready"),
            ("completed", "imported", "Import complete"),
            ("completed_with_exceptions", "exported", "Archive ready with exceptions"),
            ("completed_with_exceptions", "imported", "Import complete with exceptions"),
            ("error", "history", "Operation stopped"),
            ("cancelled", "history", "Operation paused"),
            ("interrupted", "history", "Operation interrupted"),
            ("transferred", "handoff_complete", "Archive sent to operator"),
        ]
        for status, stage, label in cases:
            with self.subTest(status=status, stage=stage):
                self.change_job(status, stage)
                self.assertEqual(self.browser("get", "text", "#progress-label"), label)
                detail = self.browser("get", "text", "#progress-detail")
                self.assertNotIn("will resume automatically", detail)
                self.assertNotIn("stale active message", detail)
        self.change_job("running", "history")
        self.assertIn("will resume automatically", self.browser("get", "text", "#progress-detail"))
        self.assertEqual(self.browser("get", "text", "#progress-label"), "Waiting for Slack rate limits")

    def change_job(self, status, stage):
        with self.fixture.changed:
            before = self.fixture.status_reads
            self.fixture.job_override = {"status": status, "stage": stage,
                                         "progress": {"stage": "waiting", "retry_in_seconds": 23,
                                                      "message": "stale active message"}}
            ready = self.fixture.changed.wait_for(lambda: self.fixture.status_reads > before, timeout=5)
            target_poll = self.fixture.status_reads
        self.assertTrue(ready)
        self.browser("wait", "--fn", 'Number(document.getElementById("events").textContent'
                     '.match(/Fixture poll (\\d+)/)[1]) >= ' + str(target_poll))


if __name__ == "__main__":
    unittest.main()
