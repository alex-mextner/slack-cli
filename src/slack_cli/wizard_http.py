"""Local, authenticated browser UI; never expose an archive or provider token."""
from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler
from importlib.resources import files
import secrets
import threading
from urllib.parse import parse_qs, urlsplit

from .auth_config import CALLBACK_PORT, provider_config
from .auth_http import AuthError
from .auth_loopback import LoginSessions, callback_page, send_page
from .auth_setup import registration_info, save_public_config
from .wizard_jobs import MigrationJobs, public_value, safe_text
from .wizard_security import authorized_request
from .wizard_launch import LaunchFiles

MAX_REQUEST = 65536
ASSETS = {"/": ("index.html", "text/html; charset=utf-8"),
          "/app.js": ("app.js", "text/javascript; charset=utf-8"),
          "/style.css": ("style.css", "text/css; charset=utf-8")}


class WizardApplication:
    def __init__(self, store, *, job_root=None, initial_archive=None):
        self.store = store
        self.secret = secrets.token_urlsafe(32)
        self.instance_nonce = secrets.token_urlsafe(32)
        self.origin = f"http://localhost:{CALLBACK_PORT}"
        self.sessions = LoginSessions(store)
        self.jobs = MigrationJobs(store, root=job_root, initial_archive=initial_archive)
        self.closed = threading.Event()
        self.launch_files = LaunchFiles()

    def status(self):
        state = self.jobs.snapshot()
        settings = state["parameters"]
        configs = {name: provider_config(name, origin=settings["server_url"],
                                         workspace=settings["workspace"])
                   for name in ("slack", "mattermost")}
        return {**state, "profiles": self.store.public_status(), "login_error": self.sessions.error,
                "applications": {name: {"ready": config["ready"], "client_id": config["client_id"],
                                         "redirect_uri": config["redirect_uri"]}
                                 for name, config in configs.items()}}

    def ensure_idle(self):
        if self.jobs.worker and self.jobs.worker.is_alive():
            raise ValueError("Wait for the current task to finish before changing accounts.")

    def action(self, path, data):
        actions = {"/api/login": self._login, "/api/logout": self._logout,
                   "/api/configure": self._configure, "/api/start": self._start,
                   "/api/cancel": self._cancel, "/api/new-export": self._new_export,
                   "/api/discover": self._discover, "/api/launch": self._launch}
        action = actions.get(path)
        if action is None:
            raise ValueError("Unknown migration action.")
        return action(data)

    def _launch(self, _data):
        return {"launch_uri": self.launch_files.create(self.origin + "/#" + self.secret)}

    def _login(self, data):
        self.ensure_idle()
        settings = self.jobs.snapshot()["parameters"]
        config = provider_config(data.get("provider"), origin=data.get("origin") or settings["server_url"],
                                 workspace=data.get("workspace") or settings["workspace"])
        with self.jobs.lock:
            if config["provider"] == "slack":
                self.jobs.parameters["workspace"] = config["workspace_id"]
            else:
                self.jobs.parameters["server_url"] = config["origin"]
        return {"authorize_url": self.sessions.begin(config)}

    def _logout(self, data):
        self.ensure_idle()
        provider = data.get("provider")
        if provider not in ("slack", "mattermost"):
            raise ValueError("Choose Slack or Mattermost.")
        settings = self.jobs.snapshot()["parameters"]
        self.store.clear(provider, origin="https://slack.com" if provider == "slack" else settings["server_url"],
                         workspace=settings["workspace"] if provider == "slack" else None)
        return {"disconnected": provider}

    def _configure(self, data):
        self.ensure_idle()
        result = save_public_config(data.get("provider"), data.get("client_id"),
                                    origin=data.get("origin"), workspace=data.get("workspace"))
        config = provider_config(data["provider"], origin=data.get("origin"), workspace=data.get("workspace"))
        with self.jobs.lock:
            if data["provider"] == "slack":
                self.jobs.parameters["workspace"] = config["workspace_id"]
            else:
                self.jobs.parameters["server_url"] = config["origin"]
        return result

    def _start(self, data):
        kind = data.get("kind")
        self.jobs.start(kind, data)
        return {"started": kind}

    def _discover(self, _data):
        self.ensure_idle()
        from .auth_discovery import discover
        return discover(root=self.store.root, force=True)

    def _new_export(self, _data):
        with self.jobs.lock:
            self.jobs.new_export()
            return self.jobs.snapshot()

    def _cancel(self, _data):
        self.jobs.cancel()
        return {"stopping": True}


def handler_for(app):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            if not self._correct_host():
                self._json(403, {"error": "Open the migration window on this computer."})
                return
            parts = urlsplit(self.path)
            if parts.path in ("/oauth/slack/callback", "/oauth/mattermost/callback"):
                self._callback(parts)
                return
            if parts.path.startswith("/api/"):
                self._api_get(parts.path)
                return
            asset = ASSETS.get(parts.path)
            if asset is None:
                self._json(404, {"error": "Page not found."})
                return
            body = files("slack_cli").joinpath("assets", asset[0]).read_bytes()
            self._respond(200, body, asset[1])

        def do_POST(self):
            if not authorized_request(self.headers, app.secret, app.origin, mutation=True):
                self._json(403, {"error": "Reopen the local migration window from slack-cli."})
                return
            try:
                data = self._request_json()
                result = app.action(urlsplit(self.path).path, data)
                self._json(200, result)
            except (ValueError, OSError, RuntimeError, TypeError, KeyError) as exc:
                self._json(400, {"error": safe_text(exc), "code": getattr(exc, "code", "invalid_request")})

        def _correct_host(self):
            return self.headers.get("Host") == urlsplit(app.origin).netloc

        def _api_get(self, path):
            if not authorized_request(self.headers, app.secret, app.origin):
                self._json(403, {"error": "Reopen the migration window from slack-cli."})
                return
            try:
                result = self._get_result(path)
                self._json(200, result)
            except (ValueError, OSError, RuntimeError) as exc:
                self._json(400, {"error": safe_text(exc)})

        def _get_result(self, path):
            if path == "/api/status":
                return app.status()
            if path == "/api/instance":
                from .wizard_instance import instance_identity
                return instance_identity(app)
            return self._setup(path)

        def _setup(self, path):
            if path != "/api/setup":
                raise ValueError("Unknown migration page.")
            return registration_info(app.jobs.snapshot()["parameters"]["server_url"])

        def _request_json(self):
            if self.headers.get("Transfer-Encoding"):
                raise ValueError("Use a fixed-size local request.")
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_REQUEST:
                raise ValueError("The local request is empty or too large.")
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError("The local request must be an object.")
            return data

        def _callback(self, parts):
            provider = parts.path.split("/")[2]
            try:
                app.sessions.callback(provider, parse_qs(parts.query, keep_blank_values=True))
            except AuthError as exc:
                send_page(self, 400, callback_page(str(exc)))
                return
            self.send_response(303)
            self.send_header("Location", "/")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _json(self, status, data):
            self._respond(status, json.dumps(public_value(data), ensure_ascii=False).encode(),
                          "application/json; charset=utf-8")

        def _respond(self, status, body, content_type):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; "
                             "connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

    return Handler
