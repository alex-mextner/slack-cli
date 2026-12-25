"""Reusable, read-only-provider desktop login and private account profiles."""
from __future__ import annotations

import sys
import threading
import time
import webbrowser

from .auth_config import canonical_origin, provider_config
from .auth_http import AuthError
from .auth_loopback import LoginSessions, bind_server, callback_handler
from .auth_oauth import refresh_record, verify_record
from .auth_store import ProfileStore


def _route_existing_login(store, provider, open_browser):
    from .wizard_instance import existing_instance, request_launch
    from .wizard_launch import open_window
    running = existing_instance(store)
    if not running:
        return
    open_window(request_launch(running), open_browser)
    raise AuthError("The migration window is already open. Connect " + provider + " there, then retry this command.",
                    code="wizard_already_open")


def login(provider="slack", *, config=None, origin=None, workspace=None,
          open_browser=True, timeout=300, store=None):
    store = store or ProfileStore()
    _route_existing_login(store, provider, open_browser)
    if config is None or not config.get("ready"):
        from .auth_discovery import discover
        discover(root=store.root)
        origin = origin or (config or {}).get("origin")
        workspace = workspace or (config or {}).get("workspace_id")
        config = provider_config(provider, origin=origin, workspace=workspace)
    sessions = LoginSessions(store)
    server = bind_server(callback_handler(sessions))
    worker = threading.Thread(target=server.serve_forever, name="slack-cli-sign-in", daemon=True)
    worker.start()
    try:
        url = sessions.begin(config)
        if open_browser:
            if not webbrowser.open(url, new=0):
                raise AuthError("Could not open a browser. Run slack-cli login --no-browser to display a sign-in link.")
        else:
            print("Open this sign-in link on this computer:", file=sys.stderr)
            print(url, file=sys.stderr)
        if not sessions.completed.wait(timeout):
            raise AuthError("Sign-in timed out. Connect again when you are ready.", code="expired_attempt")
        if sessions.error:
            raise AuthError(sessions.error)
        return sessions.result
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)


def ensure(provider, *, origin=None, workspace=None, browser=True, store=None):
    store = store or ProfileStore()
    config = provider_config(provider, origin=origin, workspace=workspace)
    credential = _saved_credential(store, config)
    if credential is not None:
        return credential
    if browser:
        return login(provider, config=config, store=store)
    name = "Slack" if provider == "slack" else "Mattermost"
    raise AuthError(f"Connect {name} in the migration window to continue.", code="reauth_required")


def _saved_credential(store, config):
    with store.locked():
        credential = store.read(config["provider"], origin=config["origin"],
                                workspace=config.get("workspace_id"))
        if not credential:
            return None
        if config["ready"] and credential.get("client_id") != config["client_id"]:
            return None
        if not _expired(credential):
            return _verified_saved_credential(store, config, credential)
        return _renew_saved_credential(store, config, credential)


def _verified_saved_credential(store, config, credential):
    if credential.get("verification_pending"):
        credential = verify_record(config, credential)
        credential.pop("verification_pending", None)
        store.save(config["provider"], credential)
    return credential


def _renew_saved_credential(store, config, credential):
    if config["provider"] != "slack" or not credential.get("refresh_token"):
        return None
    refresh_config = dict(config, client_id=credential["client_id"], ready=True)
    try:
        renewed = refresh_record(refresh_config, credential,
                                 persist=lambda value: store.save(config["provider"], value))
    except AuthError as exc:
        if exc.code == "reauth_required":
            return None
        raise
    store.save(config["provider"], renewed)
    return renewed


def _expired(credential):
    expiry = credential.get("expires_at")
    return expiry is not None and float(expiry) < time.time() + 120


class TokenSource:
    """A saved account's access token, read from disk again only when it is about to expire.

    A long export asks for the token before every page and every file.
    """

    def __init__(self, provider, **kwargs):
        self._resolve = lambda: ensure(provider, browser=False, **kwargs)
        self._credential = None
        self._lock = threading.Lock()

    def __call__(self):
        with self._lock:
            if self._credential is None or _expired(self._credential):
                self._credential = self._resolve()
            return self._credential["access_token"]


def token_for(provider, **kwargs):
    return ensure(provider, **kwargs)["access_token"]


def logout(provider, *, origin=None, workspace=None, store=None):
    store = store or ProfileStore()
    name = "Slack" if provider == "slack" else "Mattermost"
    if provider not in ("slack", "mattermost"):
        raise AuthError("Choose Slack or Mattermost.")
    with store.locked():
        if provider == "mattermost":
            if origin is None:
                active = store.read(provider, workspace=workspace)
                if not active:
                    raise AuthError("No saved Mattermost account is connected.", code="not_connected")
                origin = active["origin"]
            origin = canonical_origin(origin)
        else:
            origin = "https://slack.com"
        removed = store.clear(provider, origin=origin, workspace=workspace)
    if not removed:
        raise AuthError("No saved " + name + " account matches this logout request.", code="not_connected")
    result = {"disconnected": provider, "origin": origin, "removed_profiles": removed}
    if workspace is not None:
        result["workspace_id"] = workspace
    return result
