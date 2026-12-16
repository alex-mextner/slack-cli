"""Ordinary operator login must stay on the declared loopback and always clean up."""
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import http.client
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from slack_cli import operator_auth
from slack_cli.migration_common import MigrationError

EMAIL = "operator@example.invalid"
TOKEN = "synthetic-token-only"
PASSWORD = "synthetic-password-only"


class Response:
    def __init__(self, user=None, status=200, content=None, error=None):
        self.status = status
        self.content = content if content is not None else json.dumps(user or {
            "email": EMAIL, "roles": "system_user system_admin", "delete_at": 0}).encode()
        self.error = error

    def getheader(self, name):
        return TOKEN if name == "Token" else None

    def read(self, maximum):
        if self.error:
            raise self.error
        return self.content[:maximum]


class RestClient:
    def __init__(self, logout_errors=()):
        self.origin = "http://127.0.0.1:8065"
        self.token = None
        self.logouts = []
        self.attempts = 0
        self.logout_errors = list(logout_errors)

    def request(self, method, path, data=None):
        if (method, path) != ("POST", "/users/logout"):
            raise AssertionError("Unexpected ordinary authenticated operation")
        self.attempts += 1
        if self.logout_errors:
            raise self.logout_errors.pop(0)
        self.logouts.append(self.token)


class OperatorLoginTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.secret = Path(self.temporary.name) / "owner-password"
        self.secret.write_text(PASSWORD + "\n")
        self.secret.chmod(0o600)

    @contextmanager
    def network(self, response, logout_errors=()):
        self.client = RestClient(logout_errors)
        self.connection = MagicMock()
        self.connection.getresponse.return_value = response
        self.captured = io.StringIO()
        with patch.object(operator_auth, "Mattermost", return_value=self.client), \
             patch.object(operator_auth.http.client, "HTTPConnection", return_value=self.connection) as factory, \
             redirect_stdout(self.captured), redirect_stderr(self.captured):
            yield factory

    def assert_clean(self):
        self.assertIsNone(self.client.token)
        self.assertEqual(self.client.logouts, [TOKEN])
        self.connection.close.assert_called_once_with()
        self.assertNotIn(PASSWORD, self.captured.getvalue())
        self.assertNotIn(TOKEN, self.captured.getvalue())

    def test_normal_login_uses_declared_loopback_and_revokes_session_after_use(self):
        with self.network(Response()) as factory:
            with operator_auth.owner_session(8065, EMAIL, self.secret) as client:
                self.assertEqual(client.token, TOKEN)
            factory.assert_called_once_with("127.0.0.1", 8065, timeout=30)
        request = self.connection.request.call_args.args
        self.assertEqual(request[:2], ("POST", "/api/v4/users/login"))
        self.assertEqual(json.loads(request[2]), {"login_id": EMAIL, "password": PASSWORD})
        self.assert_clean()

    def test_role_identity_or_disabled_account_failure_still_logs_out(self):
        users = [
            {"email": EMAIL, "roles": "system_user", "delete_at": 0},
            {"email": "other@example.invalid", "roles": "system_admin", "delete_at": 0},
            {"email": EMAIL, "roles": "system_admin", "delete_at": 1},
        ]
        for user in users:
            with self.subTest(user=user), self.network(Response(user)):
                with self.assertRaises(MigrationError):
                    with operator_auth.owner_session(8065, EMAIL, self.secret):
                        self.fail("Invalid owner identity was accepted")
            self.assert_clean()

    def test_success_header_is_captured_before_json_or_stream_failure(self):
        responses = [Response(content=b"invalid json"),
                     Response(content=b"x" * (operator_auth.LIMIT + 1)),
                     Response(error=OSError("synthetic stream interruption"))]
        for response in responses:
            with self.subTest(case=type(response.error).__name__), self.network(response):
                with self.assertRaises((ValueError, OSError)):
                    with operator_auth.owner_session(8065, EMAIL, self.secret):
                        self.fail("Broken login response was accepted")
            self.assert_clean()

    def test_operation_error_still_revokes_authenticated_session(self):
        with self.network(Response()):
            with self.assertRaisesRegex(RuntimeError, "synthetic import failure"):
                with operator_auth.owner_session(8065, EMAIL, self.secret):
                    raise RuntimeError("synthetic import failure")
        self.assert_clean()

    def test_a_logout_the_listener_never_answers_cannot_fail_the_finished_run(self):
        events = []
        refused = [ConnectionRefusedError("down")] * operator_auth.LOGOUT_ATTEMPTS
        with self.network(Response(), refused), patch.object(operator_auth.time, "sleep"):
            with operator_auth.owner_session(8065, EMAIL, self.secret, events.append) as client:
                self.assertEqual(client.token, TOKEN)
        self.assertEqual(self.client.attempts, operator_auth.LOGOUT_ATTEMPTS)
        self.assertIsNone(self.client.token)
        self.assertEqual([(row["stage"], row["status"]) for row in events], [("logout", "warning")])
        self.assertNotIn(TOKEN, json.dumps(events))

    def test_a_listener_that_comes_back_during_the_retries_is_logged_out_quietly(self):
        events = []
        errors = [ConnectionRefusedError("starting"), http.client.RemoteDisconnected("reset")]
        with self.network(Response(), errors), patch.object(operator_auth.time, "sleep"):
            with operator_auth.owner_session(8065, EMAIL, self.secret, events.append):
                pass
        self.assertEqual((self.client.attempts, self.client.logouts, events), (3, [TOKEN], []))

    def test_a_logout_failure_never_replaces_the_error_of_the_work(self):
        errors = [OSError("down")] * operator_auth.LOGOUT_ATTEMPTS
        with self.network(Response(), errors), patch.object(operator_auth.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "synthetic import failure"):
                with operator_auth.owner_session(8065, EMAIL, self.secret):
                    raise RuntimeError("synthetic import failure")
        self.assertIsNone(self.client.token)

    def test_a_token_the_server_already_forgot_needs_no_warning(self):
        events = []
        with self.network(Response(), [MigrationError("mattermost_api_error", status=401)]):
            with operator_auth.owner_session(8065, EMAIL, self.secret, events.append):
                pass
        self.assertEqual((self.client.attempts, events), (1, []))

    def test_the_journal_and_console_keep_the_warning_text(self):
        from slack_cli.run_log import RunLog
        with self.network(Response(), [MigrationError("mattermost_api_error", status=500)]):
            with RunLog("server-import") as log:
                self.addCleanup(Path(log.path).unlink, missing_ok=True)
                with operator_auth.owner_session(8065, EMAIL, self.secret, log.progress):
                    pass
            rows = [json.loads(line) for line in Path(log.path).read_text().splitlines()]
        warning = next(row for row in rows if row["stage"] == "logout")
        self.assertEqual(warning["status"], "warning")
        self.assertIn("could not be logged out", warning["message"])
        self.assertIn("could not be logged out", self.captured.getvalue())

    def test_failed_http_login_never_uses_response_token_as_authorization(self):
        with self.network(Response(status=401)):
            with self.assertRaisesRegex(MigrationError, "managed_owner_login_failed"):
                with operator_auth.owner_session(8065, EMAIL, self.secret):
                    self.fail("Failed login was accepted")
        self.assertIsNone(self.client.token)
        self.assertEqual(self.client.logouts, [])
        self.connection.close.assert_called_once_with()

    def test_secret_symlink_and_oversized_secret_are_rejected_without_login(self):
        link = self.secret.with_name("secret-link")
        link.symlink_to(self.secret)
        with patch.object(operator_auth.http.client, "HTTPConnection") as network:
            with self.assertRaises(OSError):
                with operator_auth.owner_session(8065, EMAIL, link):
                    self.fail("Credential symlink was accepted")
            self.secret.write_text("x" * 8193)
            with self.assertRaisesRegex(MigrationError, "managed_owner_credential_invalid"):
                with operator_auth.owner_session(8065, EMAIL, self.secret):
                    self.fail("Oversized credential was accepted")
            network.assert_not_called()


class DeclaredOwnerTests(unittest.TestCase):
    def declaration(self, listen="127.0.0.1:8065", template="/nix/store/synthetic/config.json",
                    password="/run/secrets/owner-password"):
        fake = MagicMock()
        fake.__str__.return_value = template
        fake.is_file.return_value = True
        fake.stat.return_value = SimpleNamespace(st_size=200)
        fake.read_text.return_value = json.dumps({
            "ServiceSettings": {"ListenAddress": listen, "SiteURL": "https://chat.glide.vc"}})
        environment = ("CHATAPP_CONFIG_TEMPLATE=" + template + " CHATAPP_OWNER_EMAIL=" + EMAIL
                       + " CHATAPP_OWNER_PASSWORD_FILE=" + password)
        actual_path = Path
        def paths(value):
            return fake if value == template else actual_path(value)
        with patch.object(operator_auth, "Path", side_effect=paths):
            return operator_auth.declared_owner(environment)

    def test_origin_comes_from_immutable_listener_not_public_site_url(self):
        port, email, password = self.declaration()
        self.assertEqual((port, email, str(password)), (8065, EMAIL, "/run/secrets/owner-password"))

    def test_mutable_runtime_template_is_not_accepted_as_declaration(self):
        with self.assertRaisesRegex(MigrationError, "managed_owner_template_missing"):
            self.declaration(template="/persist/var/lib/chatapp/config/config.json")

    def test_nonlocal_or_invalid_listener_is_rejected(self):
        for listen in ("0.0.0.0:8065", "chat.glide.vc:443", "[::]:8065",
                       "127.0.0.1:0", "127.0.0.1:65536"):
            with self.subTest(listen=listen):
                with self.assertRaisesRegex(MigrationError, "managed_owner_listener_invalid"):
                    self.declaration(listen=listen)

    def test_password_must_come_from_managed_secret_location(self):
        with self.assertRaisesRegex(MigrationError, "managed_owner_credential_missing"):
            self.declaration(password="/tmp/owner-password")


if __name__ == "__main__":
    unittest.main()
