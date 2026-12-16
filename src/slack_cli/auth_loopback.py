"""One-time OAuth callbacks shared by the command line and local wizard."""
from __future__ import annotations

import html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
from urllib.parse import parse_qs, urlsplit

from .auth_config import CALLBACK_PORT
from .auth_http import AuthError
from .auth_oauth import OAuthAttempt, finish_attempt


class LoginSessions:
    def __init__(self, store):
        self.store = store
        self.attempts = {}
        self.completed = threading.Event()
        self.result = None
        self.error = None
        self._lock = threading.RLock()

    def begin(self, config):
        attempt = OAuthAttempt(config)
        with self._lock:
            self.attempts[config["provider"]] = attempt
            self.error = None
            self.result = None
            self.completed.clear()
        return attempt.url

    def callback(self, provider, query):
        values = _callback_values(query)
        with self._lock:
            attempt = self.attempts.get(provider)
        if attempt is None:
            raise AuthError("No sign-in is waiting for this response. Connect again.",
                            code="expired_attempt")
        try:
            credential = finish_attempt(attempt, values["state"], values.get("code"), values.get("error"))
            self._save_result(provider, attempt, credential)
        except AuthError as exc:
            self._record_error(provider, attempt, exc)
            raise
        return credential

    def _save_result(self, provider, attempt, credential):
        with self._lock:
            if self.attempts.get(provider) is not attempt:
                raise AuthError("A newer sign-in request replaced this response. Finish the latest one.",
                                code="expired_attempt")
            try:
                self.store.save(provider, credential)
            except OSError as exc:
                raise AuthError("Could not save the connected account in your private profile directory.") from exc
            self.result = credential
            self.error = None
            self.completed.set()

    def _record_error(self, provider, attempt, error):
        with self._lock:
            if error.code in ("invalid_state", "used_attempt") or self.attempts.get(provider) is not attempt:
                return
            self.error = str(error)
            self.completed.set()


def _callback_values(query):
    values = {}
    for key in ("state", "code", "error"):
        entries = query.get(key, [])
        if len(entries) > 1:
            raise AuthError("The provider returned a duplicate sign-in parameter.")
        if entries:
            values[key] = entries[0]
    if not values.get("state"):
        raise AuthError("The sign-in response has no request identifier.", code="invalid_state")
    return values


def callback_page(message, *, success=False):
    heading = "Account connected" if success else "Sign-in needs attention"
    return ("<!doctype html><html lang=en><meta charset=utf-8>"
            "<meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>{heading}</title><h1>{heading}</h1>"
            f"<p>{html.escape(message)}</p><p>You can return to the migration window.</p></html>").encode()


def send_page(handler, status, body, *, content_type="text/html; charset=utf-8"):
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Referrer-Policy", "no-referrer")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
    handler.end_headers()
    handler.wfile.write(body)


def callback_handler(sessions):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass  # OAuth callback URLs contain credentials; never log the request target.

        def do_GET(self):
            if self.headers.get("Host") != f"localhost:{CALLBACK_PORT}":
                send_page(self, 403, callback_page("Open sign-in from slack-cli on this computer."))
                return
            parts = urlsplit(self.path)
            valid = {f"/oauth/{name}/callback": name for name in ("slack", "mattermost")}
            provider = valid.get(parts.path)
            if provider is None:
                send_page(self, 404, callback_page("Start sign-in from slack-cli."))
                return
            try:
                sessions.callback(provider, parse_qs(parts.query, keep_blank_values=True))
            except AuthError as exc:
                send_page(self, 400, callback_page(str(exc)))
                return
            send_page(self, 200, callback_page("You are signed in. You may close this tab.", success=True))

    return Handler


def bind_server(handler):
    try:
        server = ThreadingHTTPServer(("127.0.0.1", CALLBACK_PORT), handler)
    except OSError as exc:
        raise AuthError("The migration window is already open, or port 53682 is in use. "
                        "Finish sign-in there or close the earlier slack-cli window.") from exc
    server.daemon_threads = True
    return server
