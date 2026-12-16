"""No-Python bootstrap failures stop before unverified code and show a log path."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

SOURCE = Path(__file__).resolve().parents[1] / "install.sh"


class ShellBootstrapTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="slack-cli-shell-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.bundle = self.root / "bundle"
        self.bundle.mkdir()
        self.binary = self.root / "bin"
        self.binary.mkdir()
        self.scratch = self.root / "tmp"
        self.scratch.mkdir()
        for name in ("dirname", "mktemp", "sha256sum", "shasum", "awk", "uname", "rm", "tar"):
            executable = shutil.which(name)
            if executable:
                (self.binary / name).symlink_to(executable)
        self.downloaded = self.root / "download-started"
        self.extracted = self.root / "extraction-started"
        shutil.copyfile(SOURCE, self.bundle / "install.sh")
        self.stub("curl", 'printf started > "$DOWNLOAD_MARKER"\nexit 47\n')
        self.stub("tar", 'printf started > "$EXTRACT_MARKER"\nexit 55\n')
        self.target = "x86_64-unknown-linux-gnu"
        self.stub("uname", 'case "$1" in -s) printf Linux;; -m) printf x86_64;; esac\n')

    def stub(self, name, body):
        path = self.binary / name
        path.unlink(missing_ok=True)
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o700)

    def run_bootstrap(self, pin):
        (self.bundle / "python-bootstrap.tsv").write_text(
            self.target + "\t" + pin + "\thttps://example.invalid/runtime.tar.gz\n"
        )
        lines = []
        for name in ("install.sh", "python-bootstrap.tsv"):
            digest = hashlib.sha256((self.bundle / name).read_bytes()).hexdigest()
            lines.append(digest + "  " + name)
        (self.bundle / "SHA256SUMS").write_text("\n".join(lines) + "\n")
        environment = dict(os.environ, PATH=str(self.binary), TMPDIR=str(self.scratch),
                           DOWNLOAD_MARKER=str(self.downloaded), EXTRACT_MARKER=str(self.extracted))
        result = subprocess.run(["/bin/sh", str(self.bundle / "install.sh"), "--no-launch"],
                                capture_output=True, text=True, env=environment, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(list(self.scratch.glob("slack-cli-bootstrap.*")), "Private bootstrap directory leaked")
        return result

    def assert_visible_failure(self, result):
        self.assertIn("Installation stopped.", result.stderr)
        logs = list(self.scratch.glob("slack-cli-install.*"))
        self.assertEqual(len(logs), 1)
        self.assertIn(str(logs[0]), result.stderr)
        self.assertEqual(logs[0].stat().st_mode & 0o777, 0o600)

    def test_missing_or_malformed_pin_rejected_before_network(self):
        for pin in ("", "a" * 63, "g" * 64):
            with self.subTest(pin_length=len(pin)):
                for path in self.scratch.iterdir():
                    path.unlink()
                self.downloaded.unlink(missing_ok=True)
                result = self.run_bootstrap(pin)
                self.assertFalse(self.downloaded.exists(), "An invalid runtime pin reached the downloader")
                self.assert_visible_failure(result)

    def test_download_failure_is_visible_and_cleans_temporary_files(self):
        result = self.run_bootstrap("0" * 64)
        self.assertTrue(self.downloaded.exists())
        self.assertFalse(self.extracted.exists())
        self.assert_visible_failure(result)

    def downloaded_payload(self):
        self.stub("curl", 'while [ "$1" != --output ]; do shift; done\nprintf fixture > "$2"\n')

    def test_checksum_mismatch_is_visible_before_extraction(self):
        self.downloaded_payload()
        result = self.run_bootstrap("0" * 64)
        self.assertFalse(self.extracted.exists())
        self.assert_visible_failure(result)

    def test_extraction_failure_is_visible(self):
        self.downloaded_payload()
        result = self.run_bootstrap(hashlib.sha256(b"fixture").hexdigest())
        self.assertTrue(self.extracted.exists())
        self.assert_visible_failure(result)


if __name__ == "__main__":
    unittest.main()
