"""An attachment cut short by its server resumes from the received prefix."""
from http.client import HTTPResponse
import hashlib
import io
from pathlib import Path
import tempfile
import unittest
from urllib.error import HTTPError

from slack_cli.export_api import Progress
from slack_cli.export_files import transfer

URL = "https://files.slack.com/files-pri/TTEST-FFILE/download/data.bin"
ETAG = '"stable-version"'
DATA = bytes(range(251)) * 8192  # about 2 MiB
INFO = {"id": "FFILE", "size": len(DATA)}


class Socket:
    def __init__(self, raw):
        self.raw = raw

    def makefile(self, *_args, **_kwargs):
        return io.BytesIO(self.raw)


def serve(data, *, offset=0, limit=None, etag=ETAG):
    """A real HTTP response that declares everything after offset but ends after limit bytes."""
    payload = data[offset:]
    fields = ["HTTP/1.1 " + ("206 Partial Content" if offset else "200 OK"),
              "Content-Length: " + str(len(payload)), "ETag: " + etag]
    if offset:
        fields.append(f"Content-Range: bytes {offset}-{len(data) - 1}/{len(data)}")
    body = payload if limit is None else payload[:limit]
    response = HTTPResponse(Socket("\r\n".join(fields).encode() + b"\r\n\r\n" + body))
    response.begin()
    return response


class Server:
    """Cuts consecutive responses after the scripted number of bytes, then serves in full."""

    def __init__(self, data=DATA, limits=(), failures=None):
        self.data, self.limits, self.failures = data, list(limits), failures or {}
        self.calls = []

    def __call__(self, url, headers=None):
        headers = dict(headers or {})
        self.calls.append(headers)
        if len(self.calls) in self.failures:
            raise self.failures[len(self.calls)]
        offset = int(headers["Range"][6:-1]) if "Range" in headers else 0
        return serve(self.data, offset=offset, limit=self.limits.pop(0) if self.limits else None)


class FastProgress(Progress):
    def __init__(self):
        super().__init__()
        self.waits = []

    def pause(self, seconds, **fields):
        self.waits.append(fields)


class ShortBodyResumeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.destination = Path(self.temporary.name) / "FFILE.bin"
        self.part = Path(str(self.destination) + ".part")

    def run_transfer(self, server, info=INFO):
        return transfer(server, URL, self.destination, info, FastProgress())

    def test_a_short_body_is_resumed_with_a_range_request_from_the_received_prefix(self):
        server = Server(limits=[1024 * 1024 + 5])
        size, digest = self.run_transfer(server)
        self.assertEqual(server.calls, [{}, {"Range": "bytes=1048581-", "If-Range": ETAG}])
        self.assertEqual((size, digest), (len(DATA), hashlib.sha256(DATA).hexdigest()))
        self.assertEqual(self.destination.read_bytes(), DATA)
        self.assertFalse(self.part.exists())

    def test_exhausted_attempts_keep_the_prefix_for_the_next_run(self):
        # Every response is cut after 100 bytes; each attempt must continue where the last ended.
        server = Server(limits=[100] * 6)
        with self.assertRaisesRegex(RuntimeError, "declared length"):
            self.run_transfer(server)
        self.assertEqual([call.get("Range") for call in server.calls],
                         [None] + [f"bytes={100 * step}-" for step in range(1, 6)])
        self.assertEqual(self.part.read_bytes(), DATA[:600])
        self.assertFalse(self.destination.exists())
        again = Server()
        self.run_transfer(again)
        self.assertEqual(again.calls, [{"Range": "bytes=600-", "If-Range": ETAG}])
        self.assertEqual(self.destination.read_bytes(), DATA)

    def test_expired_authorization_keeps_the_prefix_for_the_resume_after_login(self):
        expired = HTTPError(URL, 401, "Unauthorized", {}, None)
        server = Server(limits=[50], failures={2: expired})
        with self.assertRaisesRegex(RuntimeError, "authorize again and resume"):
            self.run_transfer(server)
        self.assertEqual(self.part.read_bytes(), DATA[:50])
        again = Server()
        self.run_transfer(again)
        self.assertEqual(again.calls, [{"Range": "bytes=50-", "If-Range": ETAG}])
        self.assertEqual(self.destination.read_bytes(), DATA)

    def test_bytes_that_contradict_the_expected_size_are_discarded_not_resumed(self):
        server = Server(data=DATA[:12])
        with self.assertRaisesRegex(RuntimeError, "size differs"):
            self.run_transfer(server, {"id": "FFILE", "size": 10})
        self.assertEqual(len(server.calls), 6)
        self.assertTrue(all(call == {} for call in server.calls))


if __name__ == "__main__":
    unittest.main()
