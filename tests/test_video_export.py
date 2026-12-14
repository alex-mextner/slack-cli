"""Slack clip renditions need independently verified HTTP size and version."""
from copy import deepcopy
import hashlib
from http.client import HTTPResponse
import io
from pathlib import Path
import struct
import tempfile
import threading
import unittest

from slack_cli.export_api import ExportCancelled, Progress
from slack_cli.export_files import attachment_result, metadata_revision


URL = "https://files.slack.com/files-pri/TTEST-FVIDEO/download/clip.mp4"
FTYP = struct.pack(">I4s", 32, b"ftyp") + b"isom" + b"\x00\x00\x02\x00" + b"isomiso2avc1mp41"
BODY = FTYP + struct.pack(">I4s", 88, b"mdat") + b"x" * 80
ETAG = '"synthetic-clip-version-1"'
SOURCE = {"id": "FVIDEO", "mode": "hosted", "filetype": "mp4", "mimetype": "video/mp4",
          "subtype": "slack_video", "size": len(BODY) + 77, "name": "clip.mp4",
          "is_external": False, "updated": 10, "duration_ms": 1000,
          "url_private_download": URL}


class Socket:
    def __init__(self, raw):
        self.raw = raw

    def makefile(self, *_args, **_kwargs):
        return io.BytesIO(self.raw)


def response(body, *, status=200, etag=ETAG, content_range=None,
             media_type="video/mp4", declared=None):
    headers = ["HTTP/1.1 " + str(status) + " OK", "Content-Type: " + media_type,
               "Content-Length: " + str(len(body) if declared is None else declared)]
    if etag is not None:
        headers.append("ETag: " + etag)
    if content_range is not None:
        headers.append("Content-Range: " + content_range)
    result = HTTPResponse(Socket("\r\n".join(headers).encode() + b"\r\n\r\n" + body))
    result.begin()
    return result


class FastProgress(Progress):
    def __init__(self):
        super().__init__()
        self.waits = []

    def pause(self, seconds, **fields):
        self.waits.append(seconds)


class FakeSlack:
    def __init__(self, *, body=BODY, etag=ETAG, metadata=None):
        self.body, self.etag = body, etag
        self.metadata = metadata or [SOURCE]
        self.info_calls = 0
        self.probe_calls = 0
        self.downloads = []
        self.probe_override = None
        self.response_etag = None
        self.truncate_once = False

    def call(self, method, **params):
        assert method == "files.info" and params["file"] == "FVIDEO"
        index = min(self.info_calls, len(self.metadata) - 1)
        self.info_calls += 1
        return {"file": deepcopy(self.metadata[index])}

    def open_file(self, url, headers=None):
        assert url == URL
        headers = headers or {}
        if headers.get("Range") == "bytes=0-31":
            self.probe_calls += 1
            if self.probe_override:
                return self.probe_override(self.probe_calls)
            return response(self.body[:32], status=206, etag=self.etag,
                            content_range=f"bytes 0-31/{len(self.body)}")
        self.downloads.append(dict(headers))
        offset = int(headers["Range"][6:-1]) if headers.get("Range") else 0
        payload = self.body[offset:]
        declared = len(payload)
        if self.truncate_once:
            self.truncate_once = False
            payload = payload[:40]
        return response(payload, status=206 if offset else 200,
                        etag=self.response_etag or self.etag, declared=declared,
                        content_range=f"bytes {offset}-{len(self.body)-1}/{len(self.body)}" if offset else None)


class VideoExportTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.destination = Path(self.temporary.name) / "FVIDEO.bin"

    def collect(self, api, progress=None, old_result=None):
        return attachment_result(api, SOURCE, old_result, self.destination,
                                 progress or FastProgress())

    def test_clip_uses_proven_http_total_and_preserves_original_source_size(self):
        api = FakeSlack()
        result = self.collect(api)
        self.assertEqual(result["bytes"], len(BODY))
        self.assertEqual(result["source_size"], SOURCE["size"])
        self.assertEqual(result["source_revision"], metadata_revision(SOURCE))
        self.assertEqual(result["source_metadata"]["subtype"], "slack_video")
        self.assertEqual(result["sha256"], hashlib.sha256(BODY).hexdigest())
        self.assertEqual(result["representation"]["kind"], "slack_video_mp4")
        self.assertEqual(result["representation"]["http_total_bytes"], len(BODY))
        self.assertEqual(result["representation"]["etag"], ETAG)
        self.assertTrue(result["representation"]["source_revision_verified"])
        self.assertIn("original", " ".join(result["representation"]["limitations"]))
        self.assertEqual(api.info_calls, 2)
        self.assertEqual(api.probe_calls, 2)

    def test_other_hosted_mp4_size_mismatch_still_fails_without_a_clip_probe(self):
        source = dict(SOURCE)
        source.pop("subtype")
        api = FakeSlack(metadata=[source])
        with self.assertRaisesRegex(RuntimeError, "size differs"):
            self.collect(api)
        self.assertFalse(self.destination.exists())
        self.assertEqual(api.probe_calls, 0)

    def test_probe_rejects_weak_missing_etag_bad_range_mime_and_non_mp4(self):
        invalid = [
            lambda _n: response(BODY[:32], status=206, etag='W/"weak"', content_range="bytes 0-31/120"),
            lambda _n: response(BODY[:32], status=206, etag=None, content_range="bytes 0-31/120"),
            lambda _n: response(BODY[:32], status=206, content_range="bytes 1-32/120"),
            lambda _n: response(BODY[:32], status=206, media_type="text/html", content_range="bytes 0-31/120"),
            lambda _n: response(b"x"*32, status=206, content_range="bytes 0-31/120"),
        ]
        for factory in invalid:
            with self.subTest(factory=factory):
                api = FakeSlack()
                api.probe_override = factory
                with self.assertRaises(RuntimeError):
                    self.collect(api)
                self.assertFalse(self.destination.exists())
                self.assertEqual(api.downloads, [])

    def test_download_etag_change_is_not_published(self):
        api = FakeSlack()
        api.response_etag = '"different-version"'
        with self.assertRaisesRegex(RuntimeError, "video.*changed|clip.*changed"):
            self.collect(api)
        self.assertFalse(self.destination.exists())

    def test_postcheck_rejects_changed_remote_rendition(self):
        api = FakeSlack()
        api.probe_override = lambda n: response(
            BODY[:32], status=206, etag=ETAG if n == 1 else '"changed"',
            content_range=f"bytes 0-31/{len(BODY)}")
        with self.assertRaisesRegex(RuntimeError, "video.*changed|clip.*changed"):
            self.collect(api)
        self.assertFalse(self.destination.exists())

    def test_postcheck_rejects_changed_file_metadata(self):
        api = FakeSlack(metadata=[SOURCE, {**SOURCE, "updated": 11}])
        with self.assertRaisesRegex(RuntimeError, "video.*changed|clip.*changed"):
            self.collect(api)
        self.assertFalse(self.destination.exists())

    def test_short_response_is_retried_without_accepting_partial_bytes(self):
        api = FakeSlack()
        api.truncate_once = True
        progress = FastProgress()
        result = self.collect(api, progress)
        self.assertEqual(result["bytes"], len(BODY))
        self.assertEqual(self.destination.read_bytes(), BODY)
        self.assertEqual(len(api.downloads), 2)
        self.assertEqual(len(progress.waits), 1)

    def test_interrupted_resume_is_bound_to_current_etag_and_http_total(self):
        body = FTYP + struct.pack(">I4s", 2*1024*1024 + 8, b"mdat") + b"x"*(2*1024*1024)
        event = threading.Event()
        def on_progress(value):
            if value.get("bytes", 0) >= 1024*1024:
                event.set()
        first = FakeSlack(body=body)
        with self.assertRaises(ExportCancelled):
            self.collect(first, Progress(on_progress, event))
        resumed = FakeSlack(body=body)
        result = self.collect(resumed)
        self.assertEqual(resumed.downloads, [{"Range": "bytes=1048576-", "If-Range": ETAG}])
        self.assertEqual(result["bytes"], len(body))

    def test_cached_rendition_requires_matching_current_etag(self):
        result = self.collect(FakeSlack())
        api = FakeSlack()
        self.assertEqual(self.collect(api, old_result=result), result)
        self.assertEqual(api.downloads, [])
        changed = FakeSlack(etag='"synthetic-clip-version-2"')
        replaced = self.collect(changed, old_result=result)
        self.assertEqual(len(changed.downloads), 1)
        self.assertEqual(replaced["representation"]["etag"], changed.etag)


if __name__ == "__main__":
    unittest.main()
