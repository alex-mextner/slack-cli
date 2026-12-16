"""Native uploads distinguish partial sessions from completed FileInfo."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from slack_cli.mm_api import Mattermost
from slack_cli.migration_common import MigrationError


class UploadServer(Mattermost):
    def __init__(self, content):
        super().__init__("https://mattermost.example", "synthetic-only")
        self.content, self.calls, self.sessions = content, [], {}
        self.imports, self.jobs, self.created = [], [], 0
        self.lost_completion, self.denied = False, False
        self.final_change, self.offset_change = {}, {}
        self.after_upload = None

    def request(self, method, path, data=None, raw=False):
        self.calls.append((method, path, len(data) if raw else data))
        if path == "/imports":
            return list(self.imports)
        if path == "/jobs/type/import_process?page=0&per_page=100":
            return list(self.jobs)
        if path == "/uploads" and method == "POST":
            return self.create(data)
        identifier = path.removeprefix("/uploads/")
        if self.denied:
            raise MigrationError("mattermost_api_error", status=403, path=path)
        if identifier not in self.sessions:
            raise MigrationError("mattermost_api_error", status=404, path=path)
        session = self.sessions[identifier]
        if method == "GET":
            return {**session, **self.offset_change}
        before = session["file_offset"]
        if data != self.content[before:before + len(data)]:
            raise AssertionError("Unexpected uploaded bytes")
        session["file_offset"] += len(data)
        if session["file_offset"] < session["file_size"]:
            return None
        return self.complete(identifier, session)

    def create(self, data):
        self.created += 1
        identifier = chr(ord("t") + self.created) * 26
        session = {"id": identifier, "type": "import", "filename": data["filename"],
                   "file_size": data["file_size"], "file_offset": 0,
                   "user_id": "o" * 26, "channel_id": ""}
        self.sessions[identifier] = session
        return dict(session)

    def complete(self, identifier, session):
        self.imports.append(identifier + "_" + session["filename"])
        del self.sessions[identifier]
        if self.after_upload:
            self.after_upload()
        if self.lost_completion:
            self.lost_completion = False
            raise TimeoutError("Synthetic final response was lost")
        return {"id": "f" * 26, "name": session["filename"], "size": session["file_size"],
                "user_id": session["user_id"], "channel_id": "", "delete_at": 0,
                **self.final_change}


class UploadTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.path = self.root / "native.zip"
        self.content = b"synthetic native archive"
        self.path.write_bytes(self.content)
        self.checkpoint = self.root / "upload.json"
        self.client = UploadServer(self.content)
        self.binding = {"operator_id": "o" * 26, "source_schema": 2,
                        "archive_sha256": "a" * 64, "team": "fixture"}

    def upload(self, progress=None):
        return self.client.upload(self.path, self.checkpoint, progress, self.binding)

    def large_content(self):
        self.content = b"x" * (8 * 1024 * 1024 + 3)
        self.path.write_bytes(self.content)
        self.client = UploadServer(self.content)

    def test_final_file_info_is_completion_without_getting_deleted_session(self):
        name = self.upload()
        self.assertEqual(name, "u" * 26 + "_native.zip")
        self.assertEqual([item[:2] for item in self.client.calls],
                         [("POST", "/uploads"), ("POST", "/uploads/" + "u" * 26)])
        state = json.loads(self.checkpoint.read_text())
        self.assertEqual(state["file_info"]["size"], len(self.content))
        self.assertEqual(state["binding"]["sha256"], hashlib.sha256(self.content).hexdigest())

    def test_partial_response_reads_offset_before_final_chunk(self):
        self.large_content()
        events = []
        self.upload(events.append)
        calls = [(method, path) for method, path, _ in self.client.calls]
        self.assertEqual(calls.count(("GET", "/uploads/" + "u" * 26)), 1)
        self.assertEqual(events[-1]["completed"], len(self.content))

    def test_completed_checkpoint_reuses_exact_import_without_new_upload(self):
        name = self.upload()
        self.client.calls.clear()
        self.assertEqual(self.upload(), name)
        self.assertEqual(self.client.calls, [("GET", "/imports", None)])
        self.assertEqual(self.client.created, 1)

    def test_lost_final_response_retries_with_fresh_upload_not_assumed_completion(self):
        self.client.lost_completion = True
        with self.assertRaises(TimeoutError):
            self.upload()
        self.assertNotIn("file_info", json.loads(self.checkpoint.read_text()))
        self.assertEqual(self.upload(), "v" * 26 + "_native.zip")
        self.assertEqual(self.client.created, 2)
        receipts = list(self.root.glob("unconfirmed-upload-*.json"))
        self.assertEqual(len(receipts), 1)
        self.assertEqual(json.loads(receipts[0].read_text())["id"], "u" * 26)
        self.assertEqual(len(self.client.imports), 2)

    def test_completed_checkpoint_reuses_already_running_native_job(self):
        name = self.upload()
        self.client.imports.clear()
        self.client.jobs = [{"id": "j" * 26, "status": "in_progress",
                             "data": {"import_file": name}}]
        self.assertEqual(self.upload(), name)
        self.assertEqual(self.client.created, 1)

    def test_unconfirmed_upload_with_matching_job_is_not_replaced(self):
        self.client.lost_completion = True
        with self.assertRaises(TimeoutError):
            self.upload()
        self.client.jobs = [{"id": "j" * 26, "status": "pending",
                             "data": {"import_file": "u" * 26 + "_native.zip"}}]
        with self.assertRaisesRegex(MigrationError, "upload_completion_unverified"):
            self.upload()
        self.assertEqual(self.client.created, 1)

    def test_invalid_final_info_never_becomes_completed_checkpoint(self):
        for change in ({"user_id": "x" * 26}, {"name": "other.zip"}, {"size": True},
                       {"size": 999}, {"id": "invalid"}, {"channel_id": "c" * 26},
                       {"delete_at": 1}):
            with self.subTest(change=change):
                self.checkpoint.unlink(missing_ok=True)
                self.client = UploadServer(self.content)
                self.client.final_change = change
                with self.assertRaisesRegex(MigrationError, "upload_completion_mismatch"):
                    self.upload()
                self.assertNotIn("file_info", json.loads(self.checkpoint.read_text()))

    def test_source_change_during_upload_cannot_publish_completion(self):
        self.client.after_upload = lambda: self.path.write_bytes(b"z" * len(self.content))
        with self.assertRaisesRegex(MigrationError, "upload_source_changed"):
            self.upload()
        self.assertNotIn("file_info", json.loads(self.checkpoint.read_text()))

    def test_non_404_session_error_cannot_restart_upload(self):
        self.client.lost_completion = True
        with self.assertRaises(TimeoutError):
            self.upload()
        self.client.denied = True
        with self.assertRaises(MigrationError) as raised:
            self.upload()
        self.assertEqual(raised.exception.details["status"], 403)
        self.assertEqual(self.client.created, 1)

    def test_partial_session_cannot_change_owner_or_jump_offset(self):
        self.large_content()
        for change in ({"user_id": "x" * 26}, {"file_offset": 1}, {"file_offset": True},
                       {"filename": "other.zip"}, {"file_size": 999}):
            with self.subTest(change=change):
                self.checkpoint.unlink(missing_ok=True)
                self.client = UploadServer(self.content)
                self.client.offset_change = change
                with self.assertRaises(MigrationError):
                    self.upload()
                self.assertNotIn("file_info", json.loads(self.checkpoint.read_text()))


if __name__ == "__main__":
    unittest.main()
