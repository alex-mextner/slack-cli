"""After the installer has started, a failing setup window is not "Installation stopped"."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

SOURCE = Path(__file__).resolve().parents[1] / "install.sh"


class LaunchedInstaller(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="slack-cli-shell-launch-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.bundle, self.binary, self.scratch = (self.root / name for name in ("bundle", "bin", "tmp"))
        for directory in (self.bundle, self.binary, self.scratch):
            directory.mkdir()
        for name in ("dirname", "mktemp", "sha256sum", "shasum", "awk", "rm", "mkdir", "chmod"):
            executable = shutil.which(name)
            if executable:
                (self.binary / name).symlink_to(executable)
        shutil.copyfile(SOURCE, self.bundle / "install.sh")
        self.stub("uname", 'case "$1" in -s) printf Linux;; -m) printf x86_64;; esac\n')
        self.stub("curl", 'while [ $# -gt 0 ]; do case "$1" in --output) out=$2; shift;; esac; shift; done\n'
                          'printf runtime > "$out"\n')
        self.stub("tar", 'while [ $# -gt 0 ]; do case "$1" in -C) dir=$2; shift;; esac; shift; done\n'
                         'mkdir -p "$dir/python/bin"\n'
                         'printf \'#!/bin/sh\\necho "the setup window failed" >&2\\nexit 9\\n\' > "$dir/python/bin/python3"\n'
                         'chmod +x "$dir/python/bin/python3"\n')

    def stub(self, name, body):
        path = self.binary / name
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o700)

    def test_the_installer_that_failed_after_it_started_is_not_reported_by_the_shell_too(self):
        pin = hashlib.sha256(b"runtime").hexdigest()
        (self.bundle / "python-bootstrap.tsv").write_text(
            "x86_64-unknown-linux-gnu\t" + pin + "\thttps://example.invalid/runtime.tar.gz\n")
        (self.bundle / "SHA256SUMS").write_text("\n".join(
            hashlib.sha256((self.bundle / name).read_bytes()).hexdigest() + "  " + name
            for name in ("install.sh", "python-bootstrap.tsv")) + "\n")
        environment = dict(os.environ, PATH=str(self.binary), TMPDIR=str(self.scratch))
        result = subprocess.run(["/bin/sh", str(self.bundle / "install.sh"), "--no-launch"],
                                capture_output=True, text=True, env=environment, timeout=20)
        self.assertEqual(result.returncode, 9)
        self.assertIn("the setup window failed", result.stderr)
        self.assertNotIn("Installation stopped", result.stderr)
        self.assertFalse(list(self.scratch.glob("slack-cli-bootstrap.*")))


if __name__ == "__main__":
    unittest.main()
