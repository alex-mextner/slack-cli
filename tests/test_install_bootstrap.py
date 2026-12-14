"""The Python bootstrap must preserve unrelated paths and serialize upgrades."""
import importlib.util
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import install_state
import install_runtime


class PythonBootstrapTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="slack-cli-python-installer-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "installation"

    def test_unrelated_directory_is_rejected_before_permissions_or_contents_change(self):
        self.root.mkdir(mode=0o755)
        self.root.chmod(0o755)
        (self.root / "keep.txt").write_text("unrelated")
        with self.assertRaisesRegex(ValueError, "empty directory"):
            install_state.prepare_root(self.root)
        self.assertEqual(stat.S_IMODE(self.root.stat().st_mode), 0o755)
        self.assertEqual([p.name for p in self.root.iterdir()], ["keep.txt"])
        self.assertEqual((self.root / "keep.txt").read_text(), "unrelated")

    def test_running_installation_lock_is_not_removed_or_replaced(self):
        install_state.prepare_root(self.root)
        with install_state.installation_lock(self.root):
            before = (self.root / ".install-lock/pid").read_text()
            with self.assertRaisesRegex(ValueError, "Another installer is running"):
                with install_state.installation_lock(self.root):
                    self.fail("A second installer obtained the live lock")
            self.assertEqual((self.root / ".install-lock/pid").read_text(), before)
        self.assertFalse((self.root / ".install-lock").exists())

    def test_expired_lock_is_replaced_without_touching_the_application(self):
        install_state.prepare_root(self.root)
        lock = self.root / ".install-lock"
        lock.mkdir(mode=0o700)
        (lock / "pid").write_text("123456\n")
        (self.root / "preserved.txt").write_text("older application")
        with patch.object(install_state.os, "kill", side_effect=ProcessLookupError):
            with install_state.installation_lock(self.root):
                self.assertEqual((lock / "pid").read_text().strip(), str(os.getpid()))
        self.assertEqual((self.root / "preserved.txt").read_text(), "older application")

    def test_changed_bootstrap_archive_is_rejected_before_runtime_publication(self):
        self.root.mkdir()
        bundle = self.root / "bundle"
        bundle.mkdir()
        archive = bundle / "python.tar.gz"
        archive.write_bytes(b"changed runtime archive")
        specification = {"sha256": "0" * 64}
        with patch.object(install_runtime, "python_spec", return_value=specification):
            with self.assertRaisesRegex(ValueError, "checksum mismatch"):
                install_runtime.install_python(
                    self.root, bundle, {"python_version": "3.12.15"},
                    "x86_64-unknown-linux-gnu", None, archive,
                )
        self.assertEqual(list((self.root / "python").iterdir()), [])


if __name__ == "__main__":
    unittest.main()
