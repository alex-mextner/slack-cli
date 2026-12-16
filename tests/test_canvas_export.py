"""Canvas representations retain complete HTML bytes without weakening binary checks."""
from copy import deepcopy
import hashlib
from http.client import HTTPResponse
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest

from slack_cli.export_api import ExportCancelled, Progress
from slack_cli.export_files import attachment_result, metadata_revision


URL = "https://files.slack.com/files-pri/TTEST-FCANVAS/download/canvas"
PREFIX = b'<div class="quip-canvas-content"><h1>Fixture</h1><p>'
SUFFIX = b"</p></div>"
BODY = PREFIX + b"x" * (12660 - len(PREFIX) - len(SUFFIX)) + SUFFIX
SOURCE = {"id": "FCANVAS", "mode": "quip", "filetype": "quip",
          "mimetype": "application/vnd.slack-docs", "size": 5285,
          "name": "Canvas fixture", "title": "Canvas fixture", "updated": 100,
          "edit_timestamp": 99, "is_external": False, "url_private_download": URL}


class Socket:
    def __init__(self, raw):
        self.raw = raw

    def makefile(self, *_args, **_kwargs):
        return io.BytesIO(self.raw)


def response(body=BODY, *, terminated=True, media_type="text/html; charset=utf-8",
             chunked=True, declared=None):
    fields = ["HTTP/1.1 200 OK", "Content-Type: " + media_type]
    if chunked:
        fields.append("Transfer-Encoding: chunked")
        payload = format(len(body), "x").encode() + b"\r\n" + body + b"\r\n"
        if terminated:
            payload += b"0\r\n\r\n"
    else:
        fields.append("Content-Length: " + str(len(body) if declared is None else declared))
        payload = body
    wire = "\r\n".join(fields).encode() + b"\r\n\r\n" + payload
    result = HTTPResponse(Socket(wire))
    result.begin()
    return result


class FakeSlack:
    def __init__(self, metadata=None, responses=None):
        self.metadata = metadata or [SOURCE]
        self.responses = responses or [lambda: response()]
        self.calls = []
        self.download_headers = []

    def call(self, method, **params):
        assert method == "files.info"
        self.calls.append((method, params))
        index = min(len(self.calls) - 1, len(self.metadata) - 1)
        return {"file": deepcopy(self.metadata[index])}

    def open_file(self, url, headers=None):
        assert url == URL
        self.download_headers.append(dict(headers or {}))
        index = min(len(self.download_headers) - 1, len(self.responses) - 1)
        return self.responses[index]()


class FastProgress(Progress):
    def __init__(self):
        super().__init__()
        self.waits = []

    def pause(self, seconds, **fields):
        self.waits.append((seconds, fields))


class CanvasExportTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.destination = Path(self.temporary.name) / "FCANVAS.bin"

    def collect(self, api=None, progress=None, old_result=None):
        return attachment_result(api or FakeSlack(), SOURCE, old_result,
                                 self.destination, progress or FastProgress())

    def test_canvas_size_is_source_metadata_not_rendered_html_size(self):
        api = FakeSlack()
        result = self.collect(api)
        self.assertEqual(result["bytes"], 12660)
        self.assertEqual(result["sha256"], hashlib.sha256(BODY).hexdigest())
        self.assertEqual(result["source_size"], 5285)
        self.assertEqual(result["source_revision"], metadata_revision(SOURCE))
        self.assertEqual(result["source_metadata"]["mimetype"], SOURCE["mimetype"])
        self.assertEqual(result["source_metadata"]["name"], SOURCE["name"])
        self.assertEqual(result["mimetype"], "text/html")
        self.assertTrue(result["name"].endswith(".html"))
        self.assertTrue(result["path"].endswith(".html"))
        self.assertEqual(result["representation"]["kind"], "slack_canvas_html")
        self.assertTrue(result["representation"]["transport_complete"])
        self.assertTrue(result["representation"]["source_revision_verified"])
        self.assertIn("external", " ".join(result["representation"]["limitations"]))
        self.assertEqual(self.destination.read_bytes(), BODY)
        self.assertEqual(len(api.calls), 2)

    def test_slack_renderer_explicit_void_closing_tags_are_preserved(self):
        body = (b'<div class="quip-canvas-content"><control><img src="https://example.invalid/i">'
                b'</img></control><p>fixture<br></br></p></div>')
        result = self.collect(FakeSlack(responses=[lambda: response(body)]))
        self.assertEqual(result["bytes"], len(body))
        self.assertEqual(self.destination.read_bytes(), body)

    def test_content_length_representation_can_differ_from_source_size(self):
        result = self.collect(FakeSlack(responses=[lambda: response(chunked=False)]))
        self.assertEqual(result["bytes"], len(BODY))
        self.assertEqual(result["source_size"], SOURCE["size"])

    def test_ordinary_size_mismatch_stays_fatal_even_for_canvas_looking_html(self):
        for changed in ({"mode": "hosted"}, {"filetype": "html"},
                        {"mimetype": "text/html"}):
            with self.subTest(changed=changed):
                info = {**SOURCE, **changed}
                with self.assertRaisesRegex(RuntimeError, "size differs"):
                    self.collect(FakeSlack([info]))
                self.assertFalse(self.destination.exists())

    def test_wrong_media_type_and_non_canvas_pages_are_rejected(self):
        invalid = [
            lambda: response(media_type="application/json"),
            lambda: response(b"<html><body>Login</body></html>"),
            lambda: response(b'<div class="quip-canvas-content"><form></form></div>'),
            lambda: response(b'<div class="quip-canvas-content"><script>bad()</script></div>'),
            lambda: response(PREFIX + b"truncated"),
        ]
        for factory in invalid:
            with self.subTest(factory=factory):
                with self.assertRaises(RuntimeError):
                    self.collect(FakeSlack(responses=[factory]))
                self.assertFalse(self.destination.exists())

    def test_missing_chunk_terminator_is_retried_from_zero(self):
        api = FakeSlack(responses=[lambda: response(terminated=False), lambda: response()])
        progress = FastProgress()
        result = self.collect(api, progress)
        self.assertEqual(result["bytes"], len(BODY))
        self.assertEqual(api.download_headers, [{}, {}])
        self.assertEqual(len(progress.waits), 1)
        self.assertEqual(self.destination.read_bytes(), BODY)

    def test_content_length_framing_still_rejects_short_responses(self):
        api = FakeSlack(responses=[lambda: response(chunked=False, declared=len(BODY) + 1)])
        with self.assertRaisesRegex(RuntimeError, "declared length"):
            self.collect(api)
        self.assertFalse(self.destination.exists())

    def test_cancellation_and_resume_never_trust_a_source_sized_partial(self):
        event = threading.Event()
        def on_progress(value):
            if value.get("bytes"):
                event.set()
        with self.assertRaises(ExportCancelled):
            self.collect(progress=Progress(on_progress, event))
        self.assertFalse(self.destination.exists())
        partial = Path(str(self.destination) + ".part")
        partial.write_bytes(BODY[:SOURCE["size"]])
        Path(str(partial) + ".json").write_text(json.dumps({
            "revision": metadata_revision(SOURCE), "etag": "synthetic-etag"}))
        api = FakeSlack()
        result = self.collect(api)
        self.assertEqual(api.download_headers, [{}])
        self.assertEqual(result["bytes"], len(BODY))

    def test_changed_revision_is_not_published_and_next_attempt_reads_fresh(self):
        changed = {**SOURCE, "updated": 101}
        with self.assertRaisesRegex(RuntimeError, "Canvas changed"):
            self.collect(FakeSlack([SOURCE, changed]))
        self.assertFalse(self.destination.exists())
        result = self.collect(FakeSlack([changed]))
        self.assertEqual(result["source_revision"], metadata_revision(changed))
        self.assertEqual(result["bytes"], len(BODY))

    def test_canvas_cache_requires_verified_representation_provenance(self):
        result = self.collect()
        api = FakeSlack()
        cached = self.collect(api, old_result=result)
        self.assertEqual(cached, result)
        self.assertEqual(api.download_headers, [])
        legacy = dict(result)
        legacy.pop("representation")
        api = FakeSlack()
        self.collect(api, old_result=legacy)
        self.assertEqual(api.download_headers, [{}])


if __name__ == "__main__":
    unittest.main()
