"""Pinned Mattermost 12.1.1 empty-user-channel streaming compatibility.

The response framing is reconstructed from the pinned handler/AppError schema.
CI recorded the JSONDecodeError and WriteHeader failure, not the response bytes.
"""
import copy
import io
import json
from types import SimpleNamespace
import unittest

from slack_cli.mm_api import Mattermost

USER_ID = "a" * 26
PATH = "/users/" + USER_ID + "/channels"
APP_ERROR = {
    "id": "app.channel.get_channels.not_found.app_error",
    "message": "No channels were found.",
    "detailed_error": "",
    "request_id": "b" * 26,
    "status_code": 404,
}


def streamed_error(value=None):
    return b"[" + json.dumps(value if value is not None else APP_ERROR,
                             separators=(",", ":")).encode()


class TestEmptyUserChannels(unittest.TestCase):
    def request(self, body, method="GET", path=PATH):
        client = Mattermost("https://fixture.invalid", "synthetic-test-token")
        client.opener = SimpleNamespace(open=lambda request, timeout: io.BytesIO(body))
        return client.request(method, path)

    def test_exact_pinned_empty_stream_is_empty_collection(self):
        self.assertEqual(self.request(streamed_error()), [])

    def test_optional_request_id_and_trailing_whitespace(self):
        error = copy.deepcopy(APP_ERROR)
        error.pop("request_id")
        self.assertEqual(self.request(streamed_error(error) + b"\n "), [])

    def test_valid_empty_and_populated_json_are_unchanged(self):
        self.assertEqual(self.request(b"[]"), [])
        rows = [{"id": "c" * 26, "type": "D", "name": "synthetic"}]
        self.assertEqual(self.request(json.dumps(rows).encode()), rows)

    def test_other_methods_and_endpoints_do_not_recover(self):
        cases = [
            ("POST", PATH), ("PUT", PATH), ("DELETE", PATH),
            ("GET", "/channels"),
            ("GET", PATH + "?include_deleted=true"),
            ("GET", "/users/" + "a" * 25 + "/channels"),
            ("GET", "/users/" + "A" * 26 + "/channels"),
        ]
        for method, path in cases:
            with self.subTest(method=method, path=path), self.assertRaises(json.JSONDecodeError):
                self.request(streamed_error(), method, path)

    def test_permission_and_other_error_ids_do_not_recover(self):
        for identifier in ("api.context.permissions.app_error",
                           "app.channel.get_channels.get.app_error",
                           "app.channel.get_channels.not_found.app_error.extra"):
            with self.subTest(identifier=identifier), self.assertRaises(json.JSONDecodeError):
                self.request(streamed_error(APP_ERROR | {"id": identifier}))

    def test_status_must_be_exact_integer_404(self):
        for status in ("404", 404.0, 403, 500, True, None):
            with self.subTest(status=status), self.assertRaises(json.JSONDecodeError):
                self.request(streamed_error(APP_ERROR | {"status_code": status}))

    def test_partial_channel_data_cannot_be_hidden(self):
        channel = json.dumps({"id": "c" * 26, "type": "D"}).encode()
        body = b"[" + channel + b"," + streamed_error()[1:]
        with self.assertRaises(json.JSONDecodeError):
            self.request(body)

    def test_extra_objects_or_channel_fields_are_rejected(self):
        bodies = [
            streamed_error() + b"{}",
            streamed_error(APP_ERROR | {"channels": []}),
            streamed_error(APP_ERROR | {"type": "D"}),
            streamed_error(APP_ERROR | {"props": {"channels": "unexpected"}}),
        ]
        for body in bodies:
            with self.subTest(body_length=len(body)), self.assertRaises(json.JSONDecodeError):
                self.request(body)

    def test_malformed_or_ambiguous_framing_is_not_recovered(self):
        bodies = [
            b" " + streamed_error(), b"[" + streamed_error(),
            streamed_error()[:-1], b"[{", b"[false",
            b'[{"id":"other",' + streamed_error()[2:],
        ]
        for body in bodies:
            with self.subTest(body_length=len(body)), self.assertRaises(json.JSONDecodeError):
                self.request(body)

    def test_required_error_fields_are_strings(self):
        for field in ("message", "detailed_error", "request_id"):
            with self.subTest(field=field), self.assertRaises(json.JSONDecodeError):
                self.request(streamed_error(APP_ERROR | {field: []}))
        for field in ("message", "detailed_error"):
            error = copy.deepcopy(APP_ERROR)
            error.pop(field)
            with self.subTest(missing=field), self.assertRaises(json.JSONDecodeError):
                self.request(streamed_error(error))

    def test_unrelated_valid_json_is_not_treated_as_empty(self):
        value = {"status": "OK"}
        self.assertEqual(self.request(json.dumps(value).encode()), value)
        self.assertEqual(self.request(streamed_error() + b"]"), [APP_ERROR])


if __name__ == "__main__":
    unittest.main()
