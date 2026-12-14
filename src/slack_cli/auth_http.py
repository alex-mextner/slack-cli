"""Small credential-safe OAuth transport with redirects disabled."""
from __future__ import annotations

import json
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

MAX_AUTH_BODY = 2 * 1024 * 1024


class AuthError(RuntimeError):
    """An error whose text is safe to display in the local wizard."""

    def __init__(self, message, *, code="authentication_failed"):
        super().__init__(message)
        self.code = code


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request_json(url, *, form=None, token=None, timeout=30, max_bytes=MAX_AUTH_BODY):
    if urlsplit(url).scheme != "https":
        raise AuthError("Authentication requires an HTTPS provider endpoint.")
    headers = {"Accept": "application/json", "User-Agent": "glide-slack-cli/0.2.0"}
    body = None
    if token:
        headers["Authorization"] = "Bearer " + token
    if form is not None:
        body = urlencode(form).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    request = Request(url, data=body, headers=headers)
    try:
        with build_opener(NoRedirect).open(request, timeout=timeout) as response:
            raw = response.read(max_bytes + 1)
    except HTTPError as exc:
        _http_error(exc.code)
    except (URLError, OSError, TimeoutError) as exc:
        raise AuthError("Could not reach the sign-in server. Check your connection and try again.",
                        code="network_error") from exc
    if len(raw) > max_bytes:
        raise AuthError("The sign-in server returned an oversized response.")
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeError) as exc:
        raise AuthError("The sign-in server did not return a valid response.") from exc
    if not isinstance(data, dict):
        raise AuthError("The sign-in server returned an unexpected response.")
    if data.get("ok") is False:
        _provider_error(data.get("error"))
    return data


def _http_error(status):
    if status in (401, 403):
        raise AuthError("Your sign-in has expired or was declined. Connect your account again.",
                        code="reauth_required")
    if status == 429:
        raise AuthError("The sign-in server is busy. Wait a moment and connect again.",
                        code="rate_limited")
    raise AuthError(f"The sign-in server returned HTTP {status}. Please try again.",
                    code="http_error")


def _provider_error(code):
    expired = {"invalid_auth", "token_revoked", "token_expired", "invalid_refresh_token",
               "invalid_grant", "refresh_token_revoked", "not_authed"}
    if code in expired:
        raise AuthError("Your sign-in has expired. Connect your account again.",
                        code="reauth_required")
    if code in {"missing_scope", "invalid_scope"}:
        raise AuthError("Slack has not granted the read permissions needed for this archive. Connect again.",
                        code="missing_scope")
    raise AuthError("The provider could not complete sign-in. Connect again from the migration window.",
                    code="provider_error")
