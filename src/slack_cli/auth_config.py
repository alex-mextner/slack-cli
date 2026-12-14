"""Public application settings; client secrets never belong on a user's computer."""
from __future__ import annotations

import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from .auth_http import AuthError

CALLBACK_PORT = 53682
DEFAULT_WORKSPACE = "T09LDGG3DJB"
DEFAULT_MM_ORIGIN = "https://chat.glide.vc"
SLACK_CLIENT_ID = ""
MATTERMOST_CLIENT_ID = ""
SLACK_SCOPES = (
    "channels:read", "channels:history", "groups:read", "groups:history",
    "im:read", "im:history", "mpim:read", "mpim:history", "users:read",
    "users:read.email", "files:read", "reactions:read", "emoji:read",
)


def config_root():
    base = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")))
    return base / "glide-slack-cli"


def canonical_origin(value):
    parsed = urlsplit(value)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username
            or parsed.password or parsed.query or parsed.fragment
            or parsed.path not in ("", "/")):
        raise AuthError("Use the HTTPS address of your Mattermost server, without a path.")
    try:
        port = parsed.port
    except ValueError as exc:
        raise AuthError("Use a valid HTTPS server port.") from exc
    host = parsed.hostname.lower()
    if ":" in host:
        host = "[" + host + "]"
    return "https://" + host + (":" + str(port) if port not in (None, 443) else "")


def _overrides():
    from .auth_discovery import load_public_defaults
    defaults = load_public_defaults(config_root())
    path = config_root() / "config.json"
    if not path.exists():
        return defaults
    if path.stat().st_size > 65536:
        raise AuthError("The local public application configuration is too large.")
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise AuthError("Could not read the local application configuration.") from exc
    if not isinstance(data, dict):
        raise AuthError("The local application configuration must be an object.")
    for provider, settings in data.items():
        if isinstance(settings, dict):
            defaults[provider] = {**defaults.get(provider, {}), **settings}
        else:
            defaults[provider] = settings
    return defaults


def provider_config(provider, *, client_id=None, origin=None, workspace=None):
    if provider not in ("slack", "mattermost"):
        raise AuthError("Choose Slack or Mattermost.")
    settings = _overrides().get(provider, {})
    if not isinstance(settings, dict):
        raise AuthError("Invalid public application configuration.")
    default_id = SLACK_CLIENT_ID if provider == "slack" else MATTERMOST_CLIENT_ID
    configured_id = os.environ.get("SLACK_CLI_" + provider.upper() + "_CLIENT_ID")
    base = "https://slack.com" if provider == "slack" else canonical_origin(
        origin or settings.get("origin") or DEFAULT_MM_ORIGIN)
    saved_id = settings.get("client_id")
    if provider == "mattermost":
        saved_id = saved_id if settings.get("origin", DEFAULT_MM_ORIGIN) == base else None
        default_id = default_id if base == DEFAULT_MM_ORIGIN else ""
    app_id = client_id or configured_id or saved_id or default_id
    config = {"provider": provider, "client_id": str(app_id), "origin": base,
              "redirect_uri": f"http://localhost:{CALLBACK_PORT}/oauth/{provider}/callback",
              "authorize_url": base + "/oauth/authorize",
              "token_url": base + "/oauth/access_token",
              "scopes": ["user"], "ready": bool(app_id)}
    if provider == "slack":
        config.update(authorize_url=base + "/oauth/v2/authorize",
                      token_url=base + "/api/oauth.v2.access", scopes=list(SLACK_SCOPES),
                      workspace_id=workspace or settings.get("workspace_id") or DEFAULT_WORKSPACE)
    return config


def slack_manifest():
    return {
        "display_information": {"name": "Glide Slack Migration",
                                "description": "Export your Slack history and attachments",
                                "background_color": "#192c45"},
        "oauth_config": {
            "pkce_enabled": True,
            "redirect_urls": [f"http://localhost:{CALLBACK_PORT}/oauth/slack/callback"],
            "scopes": {"user": list(SLACK_SCOPES)},
        },
        "settings": {"token_rotation_enabled": True, "org_deploy_enabled": False,
                     "socket_mode_enabled": False},
    }
