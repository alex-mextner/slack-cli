"""The remote operator route outlasts the import it starts and says what it needs."""
from __future__ import annotations

import inspect
from pathlib import Path
import subprocess
import tempfile
import unittest

from slack_cli import mm_api, operator_remote


class RemoteLimits(unittest.TestCase):
    def test_the_client_waits_longer_than_the_longest_maintenance_wait(self):
        default = inspect.signature(operator_remote.import_remote).parameters["timeout"].default
        self.assertEqual(default, operator_remote.OPERATOR_TIMEOUT)
        self.assertGreater(default, mm_api.MAINTENANCE_WAIT + 1800)


class RemoteLauncher(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.tools = self.root / "tools"
        self.tools.mkdir()

    def tool(self, name, body):
        (self.tools / name).write_text("#!/bin/sh\n" + body)
        (self.tools / name).chmod(0o755)

    def launch(self, uid):
        self.tool("id", "echo " + str(uid))
        self.tool("slack-cli", 'echo "launched $*"')
        environment = {"PATH": str(self.tools) + ":/usr/bin:/bin", "HOME": str(self.root)}
        return subprocess.run(["sh", "-c", operator_remote.REMOTE_LAUNCH, "slack-cli-server",
                               "server-import", "/srv/a.zip"], capture_output=True, text=True, env=environment, timeout=20)

    def test_an_account_that_is_not_root_is_told_what_the_route_needs(self):
        result = self.launch(1000)
        self.assertEqual(result.returncode, 126)
        self.assertIn("--ssh-user root", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_root_runs_the_installed_command(self):
        result = self.launch(0)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "launched server-import /srv/a.zip"))


if __name__ == "__main__":
    unittest.main()
