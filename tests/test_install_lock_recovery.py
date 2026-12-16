"""Crash recovery must not confuse an abandoned installer with a reused PID."""
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import time
import unittest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import install_state


class InstallerLockRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="slack-cli-lock-recovery-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "application"
        install_state.prepare_root(self.root)
        self.lock = self.root / ".install-lock"
        (self.root / "keep.txt").write_text("previous verified installation")

    def test_old_pidless_startup_lock_is_recovered(self):
        self.lock.mkdir(mode=0o700)
        old = time.time() - 120
        os.utime(self.lock, (old, old))
        with install_state.installation_lock(self.root):
            self.assertEqual((self.lock / "pid").read_text().strip(), str(os.getpid()))
        self.assertEqual((self.root / "keep.txt").read_text(), "previous verified installation")
        self.assertFalse(self.lock.exists())

    def test_recent_legacy_startup_lock_is_preserved_with_its_path(self):
        self.lock.mkdir(mode=0o700)
        with self.assertRaisesRegex(ValueError, str(self.lock)):
            with install_state.installation_lock(self.root):
                self.fail("An unproven active legacy startup was taken over")
        self.assertTrue(self.lock.is_dir())

    def test_live_legacy_pid_lock_is_not_taken_over(self):
        self.lock.mkdir(mode=0o700)
        (self.lock / "pid").write_text(str(os.getpid()) + "\n")
        with self.assertRaisesRegex(ValueError, "Another installer is running"):
            with install_state.installation_lock(self.root):
                self.fail("A running old installer was taken over")
        self.assertEqual((self.lock / "pid").read_text().strip(), str(os.getpid()))

    def _child_installer(self):
        code = ("import sys;from pathlib import Path;sys.path.insert(0,sys.argv[1]);"
                "import install_state\n"
                "with install_state.installation_lock(Path(sys.argv[2])):\n"
                " print('locked',flush=True)\n"
                " sys.stdin.readline()\n")
        child = subprocess.Popen(
            [sys.executable, "-c", code, str(SCRIPTS), str(self.root)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.addCleanup(self._stop_child, child)
        readable, _, _ = select.select([child.stdout], [], [], 5)
        self.assertTrue(readable, "Child installer did not acquire its fixture lock")
        self.assertEqual(child.stdout.readline().strip(), "locked")
        return child

    @staticmethod
    def _stop_child(child):
        if child.poll() is None:
            child.kill()
        child.wait(timeout=5)
        for stream in [child.stdin, child.stdout, child.stderr]:
            stream.close()

    def test_killed_owner_and_recycled_pid_do_not_block_a_new_install(self):
        child = self._child_installer()
        child.kill()
        child.wait(timeout=5)
        # Preserve the actual abandoned lock but model reuse of its numeric PID.
        (self.lock / "pid").write_text(str(os.getpid()) + "\n")
        with install_state.installation_lock(self.root):
            self.assertEqual((self.lock / "pid").read_text().strip(), str(os.getpid()))
        self.assertEqual((self.root / "keep.txt").read_text(), "previous verified installation")

    def test_running_child_lock_cannot_be_replaced(self):
        child = self._child_installer()
        previous = (self.lock / "pid").read_text()
        with self.assertRaisesRegex(ValueError, "Another installer is running"):
            with install_state.installation_lock(self.root):
                self.fail("A second installer acquired the running child's lock")
        self.assertIsNone(child.poll())
        self.assertEqual((self.lock / "pid").read_text(), previous)


if __name__ == "__main__":
    unittest.main()
