"""A crash between publishing the native bundle and recording it never blocks the retry."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from slack_cli import importer
from slack_cli.migration_common import MigrationError, save_json

BODY = b"synthetic native bundle"
DIGEST = hashlib.sha256(BODY).hexdigest()


class BundleRecord(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.run_directory = Path(self.temporary.name)
        self.path = self.run_directory / "mattermost-import.zip"
        self.record = self.run_directory / "bundle.json"
        self.path.write_bytes(BODY)

    def test_a_zip_without_its_record_is_replaced_not_trusted(self):
        self.assertIsNone(importer._existing_bundle(self.path))
        self.assertFalse(self.path.exists())

    def test_a_record_nobody_can_read_is_treated_the_same(self):
        for content in ("", "not json", "[]", '{"bytes": 1}'):
            with self.subTest(content=content):
                self.path.write_bytes(BODY)
                self.record.write_text(content)
                self.assertIsNone(importer._existing_bundle(self.path))
                self.assertFalse(self.path.exists())

    def test_a_record_that_matches_is_reused(self):
        self.record.write_text(json.dumps({"sha256": DIGEST, "bytes": len(BODY)}))
        self.assertEqual(importer._existing_bundle(self.path)["bytes"], len(BODY))
        self.assertTrue(self.path.exists())

    def test_a_zip_that_no_longer_matches_its_record_is_still_refused(self):
        self.record.write_text(json.dumps({"sha256": "0" * 64}))
        with self.assertRaisesRegex(MigrationError, "native_bundle_changed"):
            importer._existing_bundle(self.path)
        self.assertTrue(self.path.exists())


class InterruptedBuild(unittest.TestCase):
    """_execute twice over the same run directory, the first time failing to write the record."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.run_directory = Path(self.temporary.name)
        self.built = []

    def write_bundle(self, source, path, *arguments, **options):
        self.built.append(path)
        Path(path).write_bytes(BODY)
        return {"path": str(path), "sha256": DIGEST, "bytes": len(BODY)}

    def execute(self, failing_record):
        session = Mock()
        session.config = {"Version": "12.1.1", "MaxFileSize": "52428800"}
        session.client.native_socket = None
        session.client.origin, session.client.token = "https://chat.example.invalid", "synthetic"
        session.updates = []
        def save(path, value):
            if failing_record and Path(path).name == "bundle.json":
                raise OSError(28, "No space left on device")
            return save_json(path, value)
        with patch.object(importer, "write_bundle", self.write_bundle), patch.object(importer, "save_json", save), \
             patch.object(importer, "_native_job", return_value={"id": "job", "status": "success"}):
            return importer._execute(session, {"username": "operator"}, self.run_directory, {}, "mmctl", False)

    def test_a_disk_that_fills_after_the_bundle_is_published_does_not_block_every_retry(self):
        with self.assertRaises(OSError):
            self.execute(failing_record=True)
        self.assertTrue((self.run_directory / "mattermost-import.zip").exists())
        self.assertFalse((self.run_directory / "bundle.json").exists())
        result = self.execute(failing_record=False)  # used to die with FileNotFoundError: bundle.json
        self.assertEqual(result["job"], {"id": "job", "status": "success"})
        self.assertEqual(len(self.built), 2)
        self.assertEqual(json.loads((self.run_directory / "bundle.json").read_text())["sha256"], DIGEST)

    def test_a_complete_build_is_reused_not_rebuilt(self):
        self.execute(failing_record=False)
        self.execute(failing_record=False)
        self.assertEqual(len(self.built), 1)


if __name__ == "__main__":
    unittest.main()
