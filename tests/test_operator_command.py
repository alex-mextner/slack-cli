"""The commands printed for the server operator must run under sudo's restricted PATH."""
from __future__ import annotations

from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from slack_cli import importer
from slack_cli.operator_command import LAUNCHER, server_import_command


class OperatorCommandTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.home = root / "home"
        launcher = self.home / ".local/bin/slack-cli"
        launcher.parent.mkdir(parents=True)
        launcher.write_text('#!/bin/sh\necho "launched $*"\n')
        launcher.chmod(0o755)
        sudo = root / "bin/sudo"
        sudo.parent.mkdir()
        # sudo's secure_path knows nothing of the operator's own directories.
        sudo.write_text('#!/bin/sh\nPATH=/usr/bin:/bin\nexport PATH\nexec "$@"\n')
        sudo.chmod(0o755)
        self.environment = {
            "HOME": str(self.home),
            "PATH": str(sudo.parent) + ":" + str(launcher.parent) + ":/usr/bin:/bin",
        }

    def run_command(self, command):
        return subprocess.run(["sh", "-c", command], env=self.environment,
                              capture_output=True, text=True, timeout=20)

    def test_the_launcher_is_addressed_by_path_not_looked_up_on_sudos_path(self):
        command = server_import_command("/private/a b.zip", "glide-vc", "--execute")
        self.assertEqual(
            command,
            "sudo " + LAUNCHER + " server-import '/private/a b.zip' --team glide-vc --execute")
        result = self.run_command(command)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(),
                         "launched server-import /private/a b.zip --team glide-vc --execute")

    def test_a_bare_sudo_command_is_what_fails_there(self):
        result = self.run_command("sudo slack-cli server-import /private/a.zip")
        self.assertNotEqual(result.returncode, 0)

    def test_the_handoff_printed_for_a_member_runs_the_same_way(self):
        with patch.object(importer, "inspect_archive", return_value={}):
            plan = importer._operator_plan(Path("/private/a.zip"), "https://chat.example.invalid", "glide-vc")
        result = self.run_command(plan["server_command"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "launched server-import /path/on/the/server/slack-archive.zip --team glide-vc")
        self.assertNotIn("/private/a.zip", plan["server_command"])
        self.assertIn("/path/on/the/server/slack-archive.zip", plan["server_command_note"])


if __name__ == "__main__":
    unittest.main()
