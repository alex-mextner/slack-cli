"""Remote operator invocation forwards only a bounded private stdin packet."""
import contextlib
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from slack_cli import cli, cli_actions
from slack_cli.migration_common import MigrationError

TOKEN = "b" * 26
PROFILE = {"provider": "mattermost", "origin": "https://chat.glide.vc",
           "user_id": "a" * 26, "access_token": TOKEN, "refresh_token": "never-forward"}


class OperatorRemoteTests(unittest.TestCase):
    def test_remote_command_has_only_public_options_and_existing_ssh_controls(self):
        from slack_cli.operator_remote import remote_command
        command = remote_command("/srv/private/source.zip", host="bread-operator", user="root",
                                 port=None, team="glide-vc", execute=True,
                                 executable="/root/.local/bin/slack-cli",
                                 identity_map="/srv/private/identity-map.json", state_dir=None,
                                 allow_missing_attachments=True)
        joined = " ".join(command)
        self.assertNotIn(TOKEN, joined)
        self.assertNotIn("never-forward", joined)
        self.assertNotIn("-p", command)
        for option in ("BatchMode=yes", "StrictHostKeyChecking=yes", "ForwardAgent=no"):
            self.assertIn(option, command)
        self.assertIn("--oauth-stdin", command[-1])
        self.assertIn("--execute", command[-1])

    def test_remote_paths_cannot_be_relative_or_dot_segmented(self):
        from slack_cli.operator_remote import remote_command
        for path in ("relative.zip", "/srv/../source.zip", "/srv/source\n.zip"):
            with self.subTest(path=path), self.assertRaises((MigrationError, RuntimeError)):
                remote_command(path, host="bread-operator")

    def test_remote_mode_uses_connected_profile_and_never_reads_local_stdin(self):
        ns = cli.parser().parse_args(["server-import", "/srv/private/archive.zip",
                                      "--ssh-host", "bread-operator", "--ssh-user", "root"])
        log = SimpleNamespace(progress=lambda event: None)
        with patch.object(cli_actions.auth, "ensure", return_value=PROFILE) as authorize, \
             patch("slack_cli.operator_remote.import_remote", return_value={"status": "prepared"}) as run, \
             patch.object(cli_actions, "output"), patch.object(cli_actions, "sys") as system:
            self.assertEqual(cli_actions.server_import_command(ns, log), 0)
            authorize.assert_called_once_with("mattermost", origin="https://chat.glide.vc", browser=False)
            self.assertEqual(run.call_args.kwargs["credential"], PROFILE)
            system.stdin.read.assert_not_called()

    def test_local_pipe_mode_consumes_packet_and_never_opens_a_browser(self):
        ns = cli.parser().parse_args(["server-import", "/srv/private/archive.zip", "--oauth-stdin"])
        packet = {key: value for key, value in PROFILE.items() if key != "refresh_token"}
        packet["schema_version"] = 1
        log = SimpleNamespace(progress=lambda event: None)
        captured = {}
        def invoked(*args, **kwargs):
            captured.update(kwargs["operator_credential"])
            return {"status": "prepared"}
        with patch("slack_cli.server_import.server_import", side_effect=invoked) as run, \
             patch.object(cli_actions.auth, "ensure") as authorize, \
             patch.object(cli_actions, "output"), \
             patch.object(cli_actions, "sys", stdin=SimpleNamespace(buffer=io.BytesIO(json.dumps(packet).encode()))):
            self.assertEqual(cli_actions.server_import_command(ns, log), 0)
            self.assertEqual(captured, packet)
            self.assertEqual(run.call_args.kwargs["operator_credential"], {})
            authorize.assert_not_called()

    def test_remote_and_pipe_modes_cannot_be_combined(self):
        ns = cli.parser().parse_args(["server-import", "/srv/private/archive.zip",
                                      "--oauth-stdin", "--ssh-host", "bread-operator"])
        with patch.object(cli_actions.auth, "ensure") as authorize:
            with self.assertRaisesRegex(MigrationError, "operator_auth_mode_conflict"):
                cli_actions.server_import_command(ns, SimpleNamespace(progress=None))
            authorize.assert_not_called()


class OperatorPipeExchangeTests(unittest.TestCase):
    def test_real_child_reads_pipe_and_progress_never_contains_token(self):
        from slack_cli.operator_credentials import encode_credential
        from slack_cli.operator_remote import _exchange
        events = []
        script = (
            "import json,sys; data=json.load(sys.stdin); "
            "print('diagnostic '+data['access_token'],file=sys.stderr); "
            "print(json.dumps({'status':'prepared','user_id':data['user_id']}))"
        )
        result = _exchange([sys.executable, "-c", script], encode_credential(PROFILE),
                           events.append, TOKEN, 5)
        self.assertEqual(result, {"status": "prepared", "user_id": PROFILE["user_id"]})
        self.assertIn("[redacted]", json.dumps(events))
        self.assertNotIn(TOKEN, json.dumps(events))

    def test_remote_failure_is_reported_without_echoing_pipe_secret(self):
        from slack_cli.operator_credentials import encode_credential
        from slack_cli.operator_remote import _exchange
        events = []
        script = "import json,sys; d=json.load(sys.stdin); print(d['access_token'],file=sys.stderr); sys.exit(7)"
        with self.assertRaisesRegex(MigrationError, "operator_remote_failed") as failure:
            _exchange([sys.executable, "-c", script], encode_credential(PROFILE),
                      events.append, TOKEN, 5)
        self.assertEqual(failure.exception.details["exit_code"], 7)
        self.assertNotIn(TOKEN, str(failure.exception) + json.dumps(events))

    def test_the_sentence_that_names_the_channels_of_a_remote_stop_reaches_the_console(self):
        import os
        from slack_cli.operator_credentials import encode_credential
        from slack_cli.operator_remote import _exchange
        from slack_cli.run_log import RunLog
        stop = MigrationError("channel_adoption_unconfirmed", channel_ids=["a" * 26], count=1, unvouched_channels=[
            {"channel_id": "a" * 26, "name": "launch", "reason": "no recorded creator, holds no post of this archive"}])
        # What the remote prints when it stops, within a moment: its safe details, its verdict, its finish line.
        script = ("import sys; sys.stdin.read(); print('{\"count\": 1}', file=sys.stderr); "
                  "print('slack-cli: ' + sys.argv[1], file=sys.stderr); print('[slack-cli] finished (1)', file=sys.stderr); sys.exit(1)")
        shown = io.StringIO()
        with contextlib.redirect_stderr(shown), RunLog("server-import") as log:
            self.addCleanup(os.unlink, log.path)
            with self.assertRaisesRegex(MigrationError, "operator_remote_failed"):
                _exchange([sys.executable, "-c", script, str(stop)], encode_credential(PROFILE), log.progress, TOKEN, 5)
        self.assertIn("slack-cli: " + str(stop), shown.getvalue())
        self.assertIn("#launch (" + "a" * 26 + "): no recorded creator", Path(log.path).read_text())

    def test_unverified_profile_never_reaches_ssh(self):
        from slack_cli import operator_remote
        with patch.object(operator_remote, "Mattermost") as client, \
             patch.object(operator_remote, "_exchange") as transport:
            client.return_value.me.return_value = {
                "id": "c" * 26, "roles": "system_admin", "delete_at": 0}
            with self.assertRaisesRegex(MigrationError, "managed_owner_identity_mismatch"):
                operator_remote.import_remote("/srv/private/archive.zip", host="operator",
                                              credential=PROFILE)
            transport.assert_not_called()
            self.assertIsNone(client.return_value.token)


if __name__ == "__main__":
    unittest.main()
