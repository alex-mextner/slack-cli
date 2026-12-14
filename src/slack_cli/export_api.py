"""Read-only Slack transport with cancellable retries and strict credential routing."""
from __future__ import annotations

import json
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .auth_config import SLACK_SCOPES

SCOPES = list(SLACK_SCOPES)
METHODS = {
    "auth.test", "conversations.list", "conversations.info", "conversations.history",
    "conversations.replies", "conversations.members", "users.list",
    "users.info", "bots.info", "files.info", "reactions.get", "emoji.list",
}
FILE_HOSTS = frozenset({"files.slack.com"})


class ExportCancelled(RuntimeError):
    """The checkpoint remains usable after cancellation."""


class SlackAPIError(RuntimeError):
    def __init__(self, method, code):
        self.method = method
        self.code = code if re.fullmatch(r"[a-z0-9_]+", str(code)) else "unknown"
        super().__init__(f"{method}: {self.code}")


class FileUnavailable(RuntimeError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


class Progress:
    def __init__(self, callback=None, cancel=None):
        self.callback = callback
        self.cancel = cancel

    def check(self):
        if self.cancel is None:
            return
        cancelled = self.cancel.is_set() if hasattr(self.cancel, "is_set") else self.cancel()
        if cancelled:
            raise ExportCancelled("Export cancelled; saved progress can be resumed.")

    def emit(self, stage, **fields):
        self.check()
        if self.callback:
            self.callback({"stage": stage, **fields})
        self.check()

    def pause(self, seconds, **fields):
        self.emit("waiting", retry_in_seconds=seconds, **fields)
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.check()
            time.sleep(min(0.5, max(0, deadline - time.monotonic())))


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def retry_delay(headers):
    try:
        return max(1, int(headers.get("Retry-After", "60")))
    except (ValueError, TypeError):
        return 60


def checked_response(value, method):
    if not isinstance(value, dict):
        raise RuntimeError(f"{method}: invalid JSON response")
    if not value.get("ok"):
        raise SlackAPIError(method, value.get("error", "unknown"))
    return value


def validate_file_url(url):
    """Only the exact documented Slack file host receives a Slack token."""
    try:
        parsed = urlsplit(url)
        valid = (parsed.scheme == "https" and parsed.hostname in FILE_HOSTS
                 and parsed.port in (None, 443) and not parsed.username
                 and not parsed.password and not parsed.fragment)
    except (ValueError, TypeError):
        valid = False
    if not valid:
        raise ValueError("file URL is not an expected HTTPS Slack file host")
    return url


def page_cursor(page, method):
    cursor = page.get("response_metadata", {}).get("next_cursor", "")
    if not isinstance(cursor, str):
        raise RuntimeError(f"{method}: malformed pagination cursor")
    return cursor.strip()


class Slack:
    def __init__(self, token, *, progress=None):
        self._provider = token if callable(token) else lambda: token
        self.progress = progress or Progress()
        self._opener = build_opener(NoRedirect())
        self.token()

    def token(self):
        token = self._provider()
        if (not isinstance(token, str) or token.strip() != token
                or not token.startswith(("xoxp-", "xoxe.xoxp-"))
                or any(character.isspace() for character in token)):
            raise ValueError("provide an authorized Slack user OAuth token, not a bot token or browser cookie")
        return token

    def checkpoint(self):
        self.progress.check()

    def request(self, url, headers=None):
        self.checkpoint()
        request_headers = {"Authorization": "Bearer " + self.token(),
                           "User-Agent": "glide-slack-cli/0.2"}
        request_headers.update(headers or {})
        return Request(url, headers=request_headers)

    def call(self, method, **params):
        if method not in METHODS:
            raise ValueError("unsupported read-only Slack method")
        url = "https://slack.com/api/" + method + "?" + urlencode(params)
        for attempt in range(8):
            try:
                with self._opener.open(self.request(url, {"Accept": "application/json"}),
                                       timeout=60) as response:
                    value = json.load(response)
                return checked_response(value, method)
            except HTTPError as error:
                try:
                    delay = self._http_retry(error, attempt, method)
                finally:
                    error.close()
            except SlackAPIError as error:
                if error.code not in {"ratelimited", "internal_error", "service_unavailable"} or attempt == 7:
                    raise
                delay = min(60, 2 ** attempt)
            except (URLError, TimeoutError, ConnectionError, OSError):
                if attempt == 7:
                    raise RuntimeError(f"{method}: network retries exhausted; resume saved progress") from None
                delay = min(60, 2 ** attempt)
            self.progress.pause(delay, method=method, attempt=attempt + 1)
        raise RuntimeError(f"{method}: retries exhausted")

    @staticmethod
    def _http_retry(error, attempt, method):
        if error.code not in {429, 500, 502, 503, 504} or attempt == 7:
            raise RuntimeError(f"{method}: HTTP {error.code}; progress retained") from None
        return retry_delay(error.headers) if error.code == 429 else min(60, 2 ** attempt)

    def pages(self, method, field, **params):
        cursor, seen = "", set()
        while True:
            page = self.call(method, **{**params, **({"cursor": cursor} if cursor else {})})
            rows = page.get(field)
            if not isinstance(rows, list):
                raise RuntimeError(f"{method}: missing page data")
            yield from rows
            cursor = page_cursor(page, method)
            if not cursor:
                if page.get("has_more"):
                    raise RuntimeError(f"{method}: incomplete pagination")
                return
            if cursor in seen:
                raise RuntimeError(f"{method}: repeated pagination cursor")
            seen.add(cursor)

    def open_file(self, url, headers=None):
        """Check every redirect before constructing its authenticated request."""
        validate_file_url(url)
        for hop in range(6):
            try:
                return self._opener.open(self.request(url, headers), timeout=60)
            except HTTPError as error:
                if error.code not in {301, 302, 303, 307, 308}:
                    raise
                target = urljoin(url, error.headers.get("Location", ""))
                error.close()
                try:
                    validate_file_url(target)
                except ValueError:
                    raise FileUnavailable("redirect_outside_expected_slack_file_host") from None
                if target == url:
                    raise FileUnavailable("file_redirect_loop") from None
                url = target
        raise FileUnavailable("file_redirect_limit")
