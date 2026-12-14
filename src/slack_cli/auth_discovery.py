"""Retrieve public OAuth application IDs from the organization's fixed HTTPS origin."""
from __future__ import annotations

from importlib.resources import files
import json
import os
from pathlib import Path
import re
import tempfile
import time

from .auth_http import AuthError, request_json

PUBLIC_ORIGIN = "https://chat.glide.vc"
PUBLIC_URL = PUBLIC_ORIGIN + "/.well-known/glide-slack-cli.json"
MAX_PUBLIC_BODY = 32768
CACHE_SECONDS = 6 * 60 * 60
CACHE_NAME = "public-apps-cache.json"


def _public_section(provider, value):
    if not isinstance(value, dict):
        raise AuthError("Public application settings must be objects.")
    allowed = {"client_id", "workspace_id"} if provider == "slack" else {"client_id", "origin"}
    if set(value) - allowed:
        raise AuthError("Public application settings contain fields that cannot be shared.")
    client_id = value.get("client_id")
    if not client_id:
        return None
    pattern = r"[0-9]{1,32}\.[0-9]{1,32}" if provider == "slack" else r"[a-zA-Z0-9_-]{8,128}"
    if not isinstance(client_id, str) or re.fullmatch(pattern, client_id) is None:
        raise AuthError("The deployment returned an invalid public application ID.")
    result = {"client_id": client_id}
    if provider == "slack":
        workspace = value.get("workspace_id")
        if not isinstance(workspace, str) or re.fullmatch(r"T[A-Z0-9]{6,32}", workspace) is None:
            raise AuthError("The deployment returned an invalid Slack workspace.")
        result["workspace_id"] = workspace
    else:
        if value.get("origin") != PUBLIC_ORIGIN:
            raise AuthError("Public application settings belong to a different Mattermost server.")
        result["origin"] = PUBLIC_ORIGIN
    return result


def validate_public_settings(data):
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise AuthError("Unsupported public application configuration.")
    if set(data) - {"schema_version", "slack", "mattermost"}:
        raise AuthError("Public configuration includes unexpected fields.")
    result = {}
    for provider in ("slack", "mattermost"):
        if provider in data:
            section = _public_section(provider, data[provider])
            if section:
                result[provider] = section
    return result


def _read_cache(root):
    path = Path(root) / CACHE_NAME
    if path.is_symlink() or not path.exists() or path.stat().st_size > MAX_PUBLIC_BODY:
        return {}
    try:
        data = json.loads(path.read_text())
        validate_public_settings(data["settings"])
        return data
    except (OSError, ValueError, KeyError, TypeError, AuthError):
        return {}


def load_public_defaults(root):
    result = {}
    try:
        raw = files("slack_cli").joinpath("assets").joinpath("public-apps.json").read_text()
        result.update(validate_public_settings(json.loads(raw)))
    except (OSError, ValueError, AuthError):
        pass
    cached = _read_cache(root)
    if cached:
        result.update(validate_public_settings(cached["settings"]))
    return result


def _write_cache(root, settings):
    root = Path(root)
    if root.is_symlink():
        raise AuthError("The application configuration directory must not be a symbolic link.")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    root.chmod(0o700)
    descriptor, temporary = tempfile.mkstemp(prefix=".public-apps-", dir=root)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump({"fetched_at": time.time(), "settings": settings}, stream)
        os.replace(temporary, root / CACHE_NAME)
    finally:
        Path(temporary).unlink(missing_ok=True)


def discover(*, root=None, force=False, fetch=request_json):
    if root is None:
        from .auth_config import config_root
        root = config_root()
    cached = _read_cache(root)
    if not force and time.time() - cached.get("fetched_at", 0) < CACHE_SECONDS:
        return {"status": "cached", "providers": sorted(validate_public_settings(cached["settings"]))}
    try:
        data = fetch(PUBLIC_URL, timeout=5, max_bytes=MAX_PUBLIC_BODY)
        settings = validate_public_settings(data)
        _write_cache(root, {"schema_version": 1, **settings})
    except (AuthError, OSError, ValueError):
        return {"status": "unavailable", "providers": sorted(load_public_defaults(root)),
                "message": "Shared sign-in settings are not available yet. Existing local settings remain usable."}
    return {"status": "updated", "providers": sorted(settings)}
