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

from slack_cli.wizard_launch import LaunchFiles

ASSETS = files("slack_cli").joinpath("assets")


class NoticeFixture(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), NoticeHandler)
        self.changed = threading.Condition()
        self.status_reads = 0
        self.configured_at = None
        self.job_override = {}
        self.started = None
        self.parameters = {"scope": "dm", "workspace": "TFIXTURE", "server_url": "https://mm.example.test",
                           "team": "fixture", "output": "/tmp/source.zip", "archive": "/tmp/source.zip",
                           "source": "archive", "selection_id": "fixture-selection"}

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
            "profiles": [{"provider": "slack", "workspace_id": "TFIXTURE", "user_id": "UOWNER01"},
                         {"provider": "mattermost", "origin": "https://mm.example.test", "user_id": "owner"}],
            "login_error": "Synthetic previous login failure", "parameters": dict(self.parameters),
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
        data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        value = {}
        with self.server.changed:
            if self.path == "/api/configure":
                self.server.configured_at = self.server.status_reads
            elif self.path == "/api/new-export":
                self.server.parameters.update(source="slack", archive="", output="/tmp/new-selection.zip",
                                              selection_id="new-fixture-selection")
                self.server.job_override = {"status": "idle", "archive": "", "summary": None, "result": {}}
                value = {"parameters": dict(self.server.parameters), "job": dict(self.server.job_override)}
            elif self.path == "/api/start":
                self.server.started = data
            else:
                self.send_error(404)
                return
            self.server.changed.notify_all()
        self._send(json.dumps(value).encode(), "application/json")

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
        self.launch_files = LaunchFiles()
        self.addCleanup(self.launch_files.close)
        url = "http://localhost:" + str(self.fixture.server_port) + "/#" + secrets.token_urlsafe(32)
        self.browser("open", self.launch_files.create(url))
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

    def test_archive_source_is_visible_and_scope_is_inactive(self):
        self.assertEqual(self.browser("eval", 'document.getElementById("source-archive").checked'), "true")
        self.assertEqual(self.browser("eval", 'document.getElementById("archive-source").hidden'), "false")
        self.assertEqual(self.browser("eval", 'document.getElementById("scope-settings").disabled'), "true")
        self.browser("click", "#source-slack")
        self.browser("click", 'input[name="scope"][value="all"]')
        self.browser("click", "#prepare")
        with self.fixture.changed:
            ready = self.fixture.changed.wait_for(lambda: self.fixture.started is not None, timeout=5)
        self.assertTrue(ready)
        self.assertEqual(self.fixture.started["source"], "slack")
        self.assertEqual(self.fixture.started["scope"], "all")
        self.assertEqual(self.fixture.started["archive"], "")
        self.assertEqual(self.fixture.started["output"], "/tmp/new-selection.zip")

    def test_new_export_and_reload_preserve_unrelated_fields_without_old_archive(self):
        self.change_job("completed", "exported")
        self.browser("eval", 'document.getElementById("server-url").closest("details").open=true;'
                     'document.getElementById("ssh-host").closest("details").open=true')
        self.browser("fill", "#server-url", "https://chosen.example.test")
        self.browser("fill", "#ssh-host", "existing-operator-alias")
        self.browser("click", "#new-export")
        self.browser("wait", "--fn", 'document.getElementById("flash").textContent.includes("Choose the history")')
        self.assertEqual(self.browser("get", "value", "#server-url"), "https://chosen.example.test")
        self.assertEqual(self.browser("get", "value", "#ssh-host"), "existing-operator-alias")
        self.assertEqual(self.browser("get", "value", "#archive"), "")
        self.assertEqual(self.browser("eval", "document.activeElement.id"), '"flash"')
        self.browser("eval", 'const old=JSON.parse(sessionStorage.getItem("glide-fields"));'
                     'Object.assign(old,{source:"archive",archive:"/tmp/old.zip",selection_id:"old-selection"});'
                     'sessionStorage.setItem("glide-fields",JSON.stringify(old))')
        self.browser("reload")
        self.browser("wait", "--fn", 'document.getElementById("output").value==="/tmp/new-selection.zip"')
        self.assertEqual(self.browser("get", "value", "#archive"), "")
        self.assertEqual(self.browser("eval", 'document.getElementById("source-slack").checked'), "true")
        self.assertEqual(self.browser("get", "value", "#ssh-host"), "existing-operator-alias")
        self.browser("eval", 'document.getElementById("identity-map").closest("details").open=true')
        self.browser("fill", "#identity-map", '{"UOWNER01":"typing"}')
        self.browser("eval", 'document.getElementById("identity-map").focus();showFlash("A new background result",true)')
        self.assertEqual(self.browser("eval", "document.activeElement.id"), '"identity-map"')
        self.assertEqual(self.browser("get", "value", "#identity-map"), '{"UOWNER01":"typing"}')

    def test_delayed_poll_cannot_restore_archive_after_new_export(self):
        self.change_job("completed", "exported")
        self.browser("eval", 'window.normalFetch=window.fetch;window.fetch=(path,options)=>{'
                     'if(path!=="/api/status")return window.normalFetch(path,options);'
                     'return window.normalFetch(path,options).then(response=>new Promise(resolve=>{'
                     'window.releaseStatus=()=>resolve(response)}));};void refresh();true')
        self.browser("wait", "--fn", 'typeof window.releaseStatus==="function"')
        self.browser("click", "#new-export")
        self.browser("wait", "--fn", 'document.getElementById("flash").textContent.includes("Choose the history")')
        self.browser("eval", "window.releaseStatus();true")
        self.browser("wait", "--fn", "!polling")
        self.assertEqual(self.browser("get", "value", "#archive"), "")
        self.assertEqual(self.browser("eval", 'document.getElementById("source-slack").checked'), "true")

    def test_membership_preview_names_affected_accounts_and_native_notices(self):
        self.assertEqual(self.browser("eval", '!!document.getElementById("membership-count")'), "true")
        with self.fixture.changed:
            self.fixture.job_override = {"result": {"plan_digest": "memberships", "membership_changes": 2,
                "membership_plan": {"memberships": [{"channel_name": "project", "username": "danny"}],
                                    "team_memberships": [{"team_name": "Glide", "username": "owner"}],
                                    "expected_notices": [{"channel_name": "project", "user_id": "danny-id"}]}}}
        self.browser("wait", "--fn", 'document.getElementById("membership-count").textContent.includes("2")')
        self.assertIn("1 standard membership notice", self.browser("get", "text", "#membership-count"))
        self.browser("click", "#membership-details > summary")
        affected = self.browser("get", "text", "#membership-list")
        self.assertIn("project", affected)
        self.assertIn("danny", affected)
        self.assertIn("Glide", affected)
        self.assertIn("owner", affected)
        with self.fixture.changed:
            self.fixture.job_override = {"result": {"plan_digest": "replay", "membership_changes": 0,
                "membership_plan": {"memberships": [], "team_memberships": [], "expected_notices": []}}}
        self.browser("wait", "--fn", 'document.getElementById("membership-count").textContent.includes("No membership changes")')
        self.assertEqual(self.browser("eval", 'document.getElementById("membership-details").hidden'), "true")

    def test_email_matches_must_be_confirmed_before_the_import_can_start(self):
        with self.fixture.changed:
            self.fixture.job_override = {"result": {
                "plan_digest": "matches",
                "identity_map": {"UEVIL": "ceo", "UNEW": "slack-unew", "UOWN": "owner"},
                "new_disabled_accounts": [{"slack_id": "UNEW", "username": "slack-unew",
                                           "email": "unew@example.test", "kind": "human"}],
                "unconfirmed_identity_matches": [{"slack_id": "UEVIL", "username": "ceo",
                                                  "email": "ceo@example.test"}]}}
        self.browser("wait", "--fn", 'document.getElementById("identity-confirm").hidden===false')
        self.assertIn("UEVIL \u2192 ceo (ceo@example.test)", self.browser("get", "text", "#identity-confirm-list"))
        self.assertEqual(self.browser("eval", 'document.getElementById("execute-import").disabled'), "true")
        self.browser("eval", 'document.getElementById("identity-review").open=true')
        rows = self.browser("get", "text", "#identity-rows")
        for label in ("Matched by archive email", "New disabled account", "Existing account"):
            self.assertIn(label, rows)
        self.browser("click", "#confirm-identities")
        self.assertEqual(self.browser("eval", 'document.getElementById("execute-import").disabled'), "false")
        with self.fixture.changed:
            before = self.fixture.status_reads
            self.fixture.changed.wait_for(lambda: self.fixture.status_reads > before + 1, timeout=7)
        # A background refresh of the same plan must not undo the confirmation.
        self.assertEqual(self.browser("eval", 'document.getElementById("confirm-identities").checked'), "true")
        self.browser("click", "#execute-import")
        with self.fixture.changed:
            self.assertTrue(self.fixture.changed.wait_for(lambda: self.fixture.started is not None, timeout=5))
        self.assertEqual((self.fixture.started["kind"], self.fixture.started["confirm_identity_matches"]),
                         ("import", True))
        with self.fixture.changed:
            self.fixture.started = None
            self.fixture.job_override = {"result": {"plan_digest": "second-plan", "identity_map": {},
                "unconfirmed_identity_matches": [{"slack_id": "UEVIL", "username": "ceo",
                                                  "email": "ceo@example.test"}]}}
        self.browser("wait", "--fn", 'document.getElementById("identity-confirm-count").textContent.includes("This person is")'
                     ' && document.getElementById("confirm-identities").checked===false')
        self.assertEqual(self.browser("eval", 'document.getElementById("execute-import").disabled'), "true")

    def test_people_added_to_existing_private_channels_must_be_confirmed_before_the_import_can_start(self):
        with self.fixture.changed:
            self.fixture.job_override = {"result": {
                "plan_digest": "private", "identity_map": {},
                "private_channel_additions": [
                    {"channel_id": "CPRIV01", "channel_name": "launch", "target_channel_id": "c" * 26,
                     "usernames": ["danny", "sergey"]},
                    {"channel_id": "CPRIV02", "channel_name": "ops", "target_channel_id": "d" * 26,
                     "usernames": ["danny"]}]}}
        self.browser("wait", "--fn", 'document.getElementById("private-confirm").hidden===false')
        self.assertIn("#launch \u2190 danny, sergey", self.browser("get", "text", "#private-confirm-list"))
        self.assertIn("#ops \u2190 danny", self.browser("get", "text", "#private-confirm-list"))
        # danny is added to two channels: that is three additions but two people
        self.assertIn("add 2 people to 2 private channels", self.browser("get", "text", "#private-confirm-count"))
        self.assertEqual(self.browser("eval", 'document.getElementById("identity-confirm").hidden'), "true")
        self.assertEqual(self.browser("eval", 'document.getElementById("execute-import").disabled'), "true")
        self.browser("click", "#confirm-private")
        self.assertEqual(self.browser("eval", 'document.getElementById("execute-import").disabled'), "false")
        self.browser("click", "#execute-import")
        with self.fixture.changed:
            self.assertTrue(self.fixture.changed.wait_for(lambda: self.fixture.started is not None, timeout=5))
        self.assertEqual((self.fixture.started["kind"], self.fixture.started["confirm_private_additions"],
                          self.fixture.started["confirm_identity_matches"]), ("import", True, False))

    def test_existing_channels_must_be_confirmed_before_the_import_can_start(self):
        listed = [{"target_channel_id": "c" * 26, "channel_name": "launch", "team": "glide-vc", "kind": "public",
                   "source_id": "CPUB001", "creator_id": "", "create_at": 1700000000123, "post_count": 0,
                   "reason": "it has no recorded creator (an import made it) and holds no post of this archive"},
                  {"target_channel_id": "d" * 26, "channel_name": "ops", "team": "glide-vc", "kind": "private",
                   "source_id": "CPRIV02", "creator_id": "m" * 26, "create_at": 1700000001123, "post_count": 3,
                   "reason": "it was created by another account and holds no post of this archive"}]
        with self.fixture.changed:
            self.fixture.job_override = {"result": {"plan_digest": "adopt", "identity_map": {}, "adoption_candidates": listed}}
        self.browser("wait", "--fn", 'document.getElementById("adoption-confirm").hidden===false')
        text = self.browser("get", "text", "#adoption-confirm-list")
        self.assertIn("#launch (public, " + "c" * 26 + "): no recorded creator", text)
        self.assertIn("#ops (private, " + "d" * 26 + "): created by account " + "m" * 26, text)
        self.assertIn("holds 3 posts", text)
        self.assertIn("2 existing channels", self.browser("get", "text", "#adoption-confirm-count"))
        self.assertEqual(self.browser("eval", 'document.getElementById("execute-import").disabled'), "true")
        self.browser("click", "#confirm-adoption")
        self.assertEqual(self.browser("eval", 'document.getElementById("execute-import").disabled'), "false")
        self.browser("click", "#execute-import")
        with self.fixture.changed:
            self.assertTrue(self.fixture.changed.wait_for(lambda: self.fixture.started is not None, timeout=5))
        self.assertEqual((self.fixture.started["kind"], self.fixture.started["confirm_channel_adoption"]),
                         ("import", ["c" * 26, "d" * 26]))
        with self.fixture.changed:
            self.fixture.started = None
            self.fixture.job_override = {"result": {"plan_digest": "adopt-again", "identity_map": {}, "adoption_candidates": listed[:1]}}
        self.browser("wait", "--fn", 'document.getElementById("adoption-confirm-count").textContent.includes("an existing channel")'
                     ' && document.getElementById("confirm-adoption").checked===false')
        self.assertEqual(self.browser("eval", 'document.getElementById("execute-import").disabled'), "true")

    def test_a_finished_import_that_cut_messages_names_how_many_and_how_much(self):
        cut = {"count": 2, "post_limit": 16383, "omitted_characters": 24500, "messages": []}
        self.change_job("completed_with_exceptions", "imported", result={"status": "complete_with_exceptions", "truncated_messages": cut})
        self.assertEqual(self.browser("get", "text", "#progress-label"), "Import complete with exceptions")
        detail = self.browser("get", "text", "#progress-detail")
        self.assertIn("2 messages were cut to fit the post limit of 16,383 characters (24,500 characters omitted).", detail)
        self.change_job("completed_with_exceptions", "imported", result={"status": "complete_with_exceptions"})
        self.assertNotIn("cut to fit", self.browser("get", "text", "#progress-detail"))

    def test_a_failed_preview_after_a_finished_export_says_the_archive_is_ready(self):
        self.change_job("error", "exported", archive_ready=True, error="Connect Mattermost again",
                        archive="/tmp/source.zip")
        self.assertEqual(self.browser("get", "text", "#progress-label"),
                         "Archive ready \u2014 preview needs attention")
        detail = self.browser("get", "text", "#progress-detail")
        self.assertIn("archive is saved (2 messages)", detail)
        self.assertIn("Nothing is exported twice", detail)
        self.assertEqual(self.browser("get", "text", "#job-error"), "Connect Mattermost again")
        self.assertIn("messages", self.browser("get", "text", "#summary"))
        self.change_job("error", "history")
        self.assertEqual(self.browser("get", "text", "#progress-label"), "Operation stopped")

    def test_a_native_import_left_running_is_pending_not_a_stopped_operation(self):
        self.change_job("import_pending", "importing", error="The job is still running.",
                        error_details={"job_id": "job-7", "status": "in_progress"})
        self.assertEqual(self.browser("get", "text", "#progress-label"),
                         "Import still running on the server")
        detail = self.browser("get", "text", "#progress-detail")
        self.assertIn("job-7", detail)
        self.assertIn("Do not start another import", detail)
        self.assertEqual(self.browser("get", "text", "#job-badge"), "Import still running")
        self.assertEqual(self.browser("eval", 'document.getElementById("job-error").hidden'), "true")

    def test_status_changes_are_announced_politely_and_only_when_they_change(self):
        for identifier in ("job-badge", "progress-label"):
            self.assertEqual(self.browser("eval", 'document.getElementById("' + identifier + '").getAttribute("aria-live")'),
                             '"polite"')  # eval prints a string as JSON
        self.browser("eval", 'window.__announcements=0; for (const id of ["job-badge","progress-label"]) '
                     'new MutationObserver(rows=>{window.__announcements+=rows.length}).observe('
                     'document.getElementById(id),{subtree:true,childList:true,characterData:true}); 0')
        # Two more polls of an unchanged status: nothing is rewritten, so nothing is re-announced.
        self.change_job("preview", "preview")
        self.change_job("preview", "preview")
        self.assertEqual(self.browser("eval", "window.__announcements"), "0")
        self.change_job("error", "history")
        self.assertEqual(self.browser("get", "text", "#progress-label"), "Operation stopped")
        self.assertNotEqual(self.browser("eval", "window.__announcements"), "0")

    def change_job(self, status, stage, **extra):
        with self.fixture.changed:
            before = self.fixture.status_reads
            self.fixture.job_override = {"status": status, "stage": stage,
                                         "progress": {"stage": "waiting", "retry_in_seconds": 23,
                                                      "message": "stale active message"}, **extra}
            ready = self.fixture.changed.wait_for(lambda: self.fixture.status_reads > before, timeout=5)
            target_poll = self.fixture.status_reads
        self.assertTrue(ready)
        self.browser("wait", "--fn", 'Number(document.getElementById("events").textContent'
                     '.match(/Fixture poll (\\d+)/)[1]) >= ' + str(target_poll))


if __name__ == "__main__":
    unittest.main()
