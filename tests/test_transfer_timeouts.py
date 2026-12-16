"""A big archive is given the time it needs to be checked, and a finished upload is never thrown away."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import shutil
import tempfile
import time
import unittest
from unittest.mock import patch

from slack_cli import transfer
from slack_cli.transfer import TransferError, reply_timeout
from slack_cli.transfer_protocol import RECEIVER_SCRIPT


class SlowReceiver(unittest.TestCase):
    """The real receiver script, with a sha256sum that takes its time like a slow disk would."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="slack-cli-slow-receiver-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.data = b"synthetic archive fixture only" * 100
        self.digest = hashlib.sha256(self.data).hexdigest()
        self.archive = self.root / "source.zip"
        self.archive.write_bytes(self.data)
        self.directory = self.root / "private-drop"
        self.filename = "slack-archive-" + self.digest + ".zip"
        tools = self.root / "tools"
        tools.mkdir()
        real = shutil.which("sha256sum")
        (tools / "sha256sum").write_text('#!/bin/sh\nsleep "$HASH_DELAY"\nexec ' + real + ' "$@"\n')
        (tools / "sha256sum").chmod(0o755)
        self.tools = tools
        for name, value in (("FIRST_REPLY_SECONDS", 5), ("FINAL_REPLY_SECONDS", 1),
                            ("HASH_BYTES_PER_SECOND", 10 ** 12)):
            patcher = patch.object(transfer, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def exchange(self, delay):
        command = ["sh", "-c", RECEIVER_SCRIPT, "slack-cli-receive", str(self.directory), self.filename,
                   str(len(self.data)), self.digest]
        environment = {"PATH": str(self.tools) + os.pathsep + os.environ["PATH"], "HASH_DELAY": str(delay)}
        with patch.dict(os.environ, environment):
            return transfer._exchange(self.archive, command, None, None)

    def test_the_wait_grows_with_the_archive(self):
        self.assertAlmostEqual(reply_timeout(120, 0), 120)
        with patch.object(transfer, "HASH_BYTES_PER_SECOND", 20 * 1024 * 1024):
            self.assertGreater(reply_timeout(120, 60 * 1024 ** 3), 3000)  # 60 GiB: nearly an hour
            self.assertLess(reply_timeout(120, 50 * 1024 ** 2), 125)

    def test_a_check_that_outlasts_the_first_wait_is_waited_for_once_more(self):
        reply, _ = self.exchange(1.4)  # the first wait is 1 s, the second brings it to 2 s
        self.assertEqual(reply["status"], "verified")
        self.assertEqual((self.directory / self.filename).read_bytes(), self.data)

    def test_a_check_that_takes_longer_still_keeps_the_upload_and_the_server_finishes_it(self):
        with self.assertRaises(TransferError) as caught:
            self.exchange(2.6)
        self.assertIn("not discarded", str(caught.exception))
        published = self.directory / self.filename
        deadline = time.monotonic() + 8
        while not published.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertEqual(published.read_bytes(), self.data)
        self.assertEqual(list(self.directory.glob(".slack-cli-upload.*")), [])
        reply, _ = self.exchange(0)  # the next attempt finds it and sends nothing
        self.assertEqual(reply["status"], "already_present")

    def test_a_receiver_that_never_answers_at_all_is_still_stopped(self):
        command = ["sh", "-c", "exec sleep 30"]
        with patch.object(transfer, "FIRST_REPLY_SECONDS", 0.3):
            started = time.monotonic()
            with self.assertRaises(TransferError):
                transfer._exchange(self.archive, command, None, None)
        self.assertLess(time.monotonic() - started, 10)


if __name__ == "__main__":
    unittest.main()
