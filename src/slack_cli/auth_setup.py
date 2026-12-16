"""One-time public application registration helpers for the workspace operator."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import tempfile
from urllib.parse import urlencode

from .auth_config import (CALLBACK_PORT, DEFAULT_MM_ORIGIN, DEFAULT_WORKSPACE,
                          canonical_origin, config_root, provider_config, slack_manifest)
from .auth_http import AuthError


def registration_info(origin=DEFAULT_MM_ORIGIN):
    origin = canonical_origin(origin)
    manifest = slack_manifest()
    mattermost = {
        "is_public": True, "is_trusted": False, "name": "Glide Slack Migration",
        "description": "Import your Slack history and attachments",
        "homepage": "https://github.com/alex-mextner/slack-cli",
        "callback_urls": [f"http://localhost:{CALLBACK_PORT}/oauth/mattermost/callback"],
    }
    return {"slack_manifest": manifest, "mattermost_application": mattermost,
            "slack_registration_url": "https://api.slack.com/apps?" + urlencode(
                {"new_app": "1", "manifest_json": json.dumps(manifest, separators=(",", ":"))}),
            "mattermost_registration_url": origin + "/integrations/oauth2-apps",
            "mattermost_registration_api": origin + "/api/v4/oauth/apps",
            "slack_callback": manifest["oauth_config"]["redirect_urls"][0],
            "mattermost_callback": mattermost["callback_urls"][0]}


def save_public_config(provider, client_id, *, origin=None, workspace=None):
    patterns = {"slack": r"[0-9]{1,32}\.[0-9]{1,32}", "mattermost": r"[a-zA-Z0-9_-]{8,128}"}
    if provider not in patterns or not isinstance(client_id, str):
        raise AuthError("Choose Slack or Mattermost and paste its public Client ID.")
    if re.fullmatch(patterns[provider], client_id.strip()) is None:
        raise AuthError("This does not look like a public Client ID. Do not paste a token or client secret.")
    config = provider_config(provider, client_id=client_id.strip(), origin=origin, workspace=workspace)
    record = {"client_id": config["client_id"]}
    if provider == "slack":
        if re.fullmatch(r"T[A-Z0-9]{6,32}", config["workspace_id"]) is None:
            raise AuthError("Enter the Slack workspace ID beginning with T.")
        record["workspace_id"] = config["workspace_id"]
    else:
        record["origin"] = config["origin"]
    root = config_root()
    if root.is_symlink():
        raise AuthError("The configuration directory must not be a symbolic link.")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    root.chmod(0o700)
    path = root / "config.json"
    if path.is_symlink():
        raise AuthError("The configuration file must not be a symbolic link.")
    data = json.loads(path.read_text()) if path.exists() else {}
    data[provider] = record
    _atomic_config(path, data)
    return {"provider": provider, "ready": True, "client_id": record["client_id"]}


def _atomic_config(path, data):
    descriptor, temporary = tempfile.mkstemp(prefix=".config-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(data, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
