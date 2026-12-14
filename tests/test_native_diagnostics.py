"""Failure artifacts survive native fixture cleanup without retaining credentials."""
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import native_acceptance as native
from slack_cli.migration_common import MigrationError


class NativeDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.output = self.root / "artifacts"
        self.shared = self.root / "shared"
        self.shared.mkdir()
        self.token = "synthetic-private-oauth-value"
        self.environment = patch.dict(os.environ, {
            "NATIVE_REPORT_DIR": str(self.output),
            "NATIVE_SHARED_DIR": str(self.shared),
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.original_umask = os.umask(0o077)
        self.addCleanup(os.umask, self.original_umask)

    def fail_acceptance(self, root, log, secrets=None):
        if secrets is not None:
            secrets.append(self.token)
        self.fixture_root = root
        reports = root / "state" / "synthetic-run" / "reports"
        reports.mkdir(parents=True)
        errors = [{"field_name": "post.user",
                   "error": 'reference to unknown user "owner"'}]
        report = {"returncode": 0, "stdout": json.dumps({
            "total_lines": 9, "errors": errors,
            "access_token": self.token,
        }), "stderr": "Bearer " + self.token}
        (reports / "mmctl-import-validate.json").write_text(json.dumps(report))
        (reports / "credentials.json").write_text(self.token)
        (root / "mattermost-import.zip").write_bytes(b"must not be retained")
        (root / "credential-config.json").write_text(self.token)
        log.event("synthetic-validation", count=1)
        raise MigrationError("validation_failed", errors=1, password=self.token)

    def run_main(self, callback):
        with patch.object(native, "acceptance", side_effect=callback):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                native.main()

    def test_reports_and_finished_runlog_survive_temporary_cleanup(self):
        with self.assertRaisesRegex(MigrationError, "validation_failed"):
            self.run_main(self.fail_acceptance)
        self.assertFalse(self.fixture_root.exists())
        reports = list((self.output / "failure" / "reports").glob("*.json"))
        self.assertEqual(len(reports), 1)
        report = json.loads(reports[0].read_text())
        summary = json.loads(report["stdout"])
        self.assertEqual(summary["errors"][0]["field_name"], "post.user")
        self.assertEqual(report["returncode"], 0)
        run_log = json.loads((self.output / "failure" / "run-log.json").read_text())
        self.assertIn('"stage": "finish"', run_log["text"])
        failure = json.loads((self.output / "failure" / "failure.json").read_text())
        self.assertEqual(failure["code"], "validation_failed")
        self.assertEqual(failure["details"], {"errors": 1})
        self.assertEqual(len(list(self.output.rglob("*-import-validate.json"))), 1)
        self.assertFalse(list(self.output.rglob("*.zip")))
        self.assertFalse(list(self.output.rglob("*credential*")))

    def test_copied_files_are_private_and_all_known_credentials_are_redacted(self):
        with self.assertRaises(MigrationError):
            self.run_main(self.fail_acceptance)
        files = [path for path in self.output.rglob("*") if path.is_file()]
        self.assertTrue(files)
        for path in files:
            self.assertNotIn(self.token, path.read_text())
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertIn("[REDACTED]", next(
            (self.output / "failure" / "reports").glob("*.json")).read_text())

    def test_non_migration_exception_message_is_not_persisted(self):
        def fail(root, log, secrets=None):
            self.fixture_root = root
            raise RuntimeError("password must never escape " + self.token)
        with self.assertRaises(RuntimeError):
            self.run_main(fail)
        failure = json.loads((self.output / "failure" / "failure.json").read_text())
        self.assertEqual(failure["exception"], "RuntimeError")
        self.assertNotIn(self.token, json.dumps(failure))
        self.assertNotIn("password must never escape", json.dumps(failure))

    def test_diagnostic_write_error_keeps_original_failure(self):
        error = MigrationError("validation_failed", errors=1)
        with patch.object(native, "preserve_failure", create=True,
                          side_effect=OSError("private diagnostic write failed")):
            with self.assertRaises(MigrationError) as raised:
                self.run_main(lambda *_args: (_ for _ in ()).throw(error))
        self.assertIs(raised.exception, error)

    def test_symlinks_and_oversized_reports_are_not_read(self):
        report_root = self.root / "fixture" / "state" / "run" / "reports"
        report_root.mkdir(parents=True)
        secret = self.root / "private"
        secret.write_text(self.token)
        (report_root / "mmctl-linked.json").symlink_to(secret)
        (report_root / "mmctl-huge.json").write_bytes(b"x" * (4 * 1024 * 1024 + 1))
        log = type("Log", (), {"path": None})()
        native.preserve_failure(self.root / "fixture", self.output, log,
                                MigrationError("validation_failed"), [self.token])
        self.assertFalse(list((self.output / "failure" / "reports").glob("*.json")))
        failure = json.loads((self.output / "failure" / "failure.json").read_text())
        self.assertEqual({row["status"] for row in failure["reports"]}, {"skipped"})
        self.assertNotIn(self.token, json.dumps(failure))


if __name__ == "__main__":
    unittest.main()
