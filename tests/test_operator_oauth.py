"""Borrowed OAuth is validated against the declared owner and never revoked."""
from contextlib import contextmanager
import copy
import io
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from slack_cli import operator_auth, server_import
from slack_cli.migration_common import MigrationError

ORIGIN = "https://chat.glide.vc"
USER = "a" * 26
TOKEN = "b" * 26
EMAIL = "operator@example.invalid"


def credential():
    return {"schema_version": 1, "provider": "mattermost", "origin": ORIGIN,
            "user_id": USER, "access_token": TOKEN}


class BorrowedClient:
    def __init__(self, origin, access_token=None):
        self.origin, self.token = origin, access_token
        self.calls = []
        self.user = {"id": USER, "email": EMAIL, "roles": "system_user system_admin",
                     "delete_at": 0}

    def request(self, method, path, data=None):
        self.calls.append((method, path))
        if (method, path) != ("GET", "/users/me"):
            raise AssertionError("A borrowed session must not be revoked")
        return self.user


class OperatorOAuthTests(unittest.TestCase):
    @contextmanager
    def client(self, **changes):
        instance = BorrowedClient("http://127.0.0.1:8065")
        instance.user.update(changes)
        def factory(origin, access_token=None):
            self.assertEqual(origin, instance.origin)
            instance.token = access_token
            return instance
        with patch.object(operator_auth, "Mattermost", side_effect=factory):
            yield instance

    def test_success_clears_ephemeral_client_but_keeps_callers_profile(self):
        profile = credential()
        before = copy.deepcopy(profile)
        with self.client() as instance:
            with operator_auth.borrowed_session(8065, EMAIL, ORIGIN, profile) as client:
                self.assertEqual(client.token, TOKEN)
            self.assertIsNone(instance.token)
            self.assertEqual(instance.calls, [("GET", "/users/me")])
        self.assertEqual(profile, before)

    def test_import_failure_keeps_borrowed_profile_and_clears_client(self):
        with self.client() as instance:
            with self.assertRaisesRegex(RuntimeError, "synthetic failure"):
                with operator_auth.borrowed_session(8065, EMAIL, ORIGIN, credential()):
                    raise RuntimeError("synthetic failure")
            self.assertIsNone(instance.token)
            self.assertEqual(instance.calls, [("GET", "/users/me")])

    def test_origin_mismatch_rejected_before_token_is_sent(self):
        with patch.object(operator_auth, "Mattermost") as network:
            with self.assertRaisesRegex(MigrationError, "operator_origin_mismatch"):
                with operator_auth.borrowed_session(8065, EMAIL, "https://other.invalid", credential()):
                    self.fail("Foreign origin was accepted")
            network.assert_not_called()

    def test_wrong_actor_disabled_or_nonadmin_is_rejected_without_logout(self):
        invalid = [{"id": "c" * 26}, {"delete_at": 1}, {"roles": "system_user"},
                   {"email": "different@example.invalid"}]
        for change in invalid:
            with self.subTest(change=change), self.client(**change) as instance:
                with self.assertRaises(MigrationError):
                    with operator_auth.borrowed_session(8065, EMAIL, ORIGIN, credential()):
                        self.fail("Unverified actor was accepted")
                self.assertIsNone(instance.token)
                self.assertEqual(instance.calls, [("GET", "/users/me")])

    def test_operator_selection_uses_borrowed_session_without_reading_owner_password(self):
        profile = credential()
        with patch.object(server_import, "_systemctl",
                          return_value=SimpleNamespace(stdout="declared environment")), \
             patch.object(server_import, "declared_owner",
                          return_value=(8065, EMAIL, Path("/run/secrets/stale-password"))), \
             patch.object(server_import, "declared_origin", return_value=ORIGIN), \
             patch.object(server_import, "owner_session") as password, \
             patch.object(server_import, "borrowed_session") as borrowed:
            server_import._operator_session(profile)
            borrowed.assert_called_once_with(8065, EMAIL, ORIGIN, profile)
            password.assert_not_called()


class OperatorPacketTests(unittest.TestCase):
    def reader(self, raw):
        from slack_cli.operator_credentials import read_credential
        return read_credential(io.BytesIO(raw))

    def test_pipe_packet_round_trip_is_minimal_and_bounded(self):
        from slack_cli.operator_credentials import encode_credential
        packet = encode_credential({**credential(), "refresh_token": "never-forward-this",
                                     "username": "operator"})
        self.assertNotIn(b"refresh_token", packet)
        self.assertNotIn(b"never-forward-this", packet)
        self.assertEqual(self.reader(packet), credential())

    def test_malformed_payloads_are_redacted_domain_errors(self):
        cases = [b"not json", b"[]", b"x" * 16385,
                 json.dumps({**credential(), "access_token": "bad\ntoken"}).encode(),
                 json.dumps({**credential(), "user_id": "not-an-id"}).encode(),
                 json.dumps({**credential(), "provider": "slack"}).encode(),
                 json.dumps({**credential(), "schema_version": 2}).encode(),
                 json.dumps({**credential(), "unexpected": "extra"}).encode()]
        for raw in cases:
            with self.subTest(length=len(raw)):
                with self.assertRaises(MigrationError) as error:
                    self.reader(raw)
                self.assertNotIn(TOKEN, str(error.exception))
                self.assertNotIn("bad\ntoken", str(error.exception))

    def test_interactive_token_pasting_is_not_offered(self):
        stream = io.BytesIO(json.dumps(credential()).encode())
        stream.isatty = lambda: True
        from slack_cli.operator_credentials import read_credential
        with self.assertRaisesRegex(MigrationError, "operator_credential_pipe_required"):
            read_credential(stream)


if __name__ == "__main__":
    unittest.main()
