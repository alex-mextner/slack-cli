"""OAuth authorization-code + S256 PKCE for public desktop applications."""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import threading
import time
from urllib.parse import urlencode

from .auth_http import AuthError, request_json


def pkce_challenge(verifier):
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


class OAuthAttempt:
    def __init__(self, config, *, timeout=300):
        if not config.get("ready"):
            raise AuthError("This installation has no registered sign-in application. Update slack-cli to the latest release.",
                            code="app_not_configured")
        self.config = config
        self.state = secrets.token_urlsafe(32)
        self.verifier = secrets.token_urlsafe(64)
        self.deadline = time.monotonic() + timeout
        self._claimed = False
        self._lock = threading.Lock()

    @property
    def url(self):
        values = {"client_id": self.config["client_id"], "redirect_uri": self.config["redirect_uri"],
                  "state": self.state, "response_type": "code",
                  "code_challenge": pkce_challenge(self.verifier), "code_challenge_method": "S256"}
        if self.config["provider"] == "slack":
            values.update(scope="", user_scope=",".join(self.config["scopes"]),
                          team=self.config["workspace_id"])
        else:
            values["scope"] = "user"
        return self.config["authorize_url"] + "?" + urlencode(values)

    def claim(self, state, code, error=None):
        with self._lock:
            if not isinstance(state, str) or not state.isascii() or not hmac.compare_digest(state, self.state):
                raise AuthError("This sign-in response does not match the request. Start again.",
                                code="invalid_state")
            if self._claimed:
                raise AuthError("This sign-in response was already received. Return to the migration window.",
                                code="used_attempt")
            if time.monotonic() >= self.deadline:
                raise AuthError("This sign-in link has expired. Connect again.", code="expired_attempt")
            self._claimed = True
            if error:
                raise AuthError("Sign-in was cancelled. You can connect again whenever you are ready.",
                                code="access_denied")
            if not isinstance(code, str) or not code or len(code) > 4096:
                raise AuthError("The provider returned no valid sign-in code.")
            return {"client_id": self.config["client_id"], "redirect_uri": self.config["redirect_uri"],
                    "grant_type": "authorization_code", "code": code, "code_verifier": self.verifier}


def _slack_record(config, response, record):
    token = response.get("authed_user", response if record else {})
    if not isinstance(token, dict):
        raise AuthError("Slack returned an invalid user authorization response.")
    if token.get("token_type", "user") != "user":
        raise AuthError("Slack returned a bot grant. Authorize your own user account instead.")
    team_data = response.get("team") or {}
    if not isinstance(team_data, dict):
        raise AuthError("Slack returned an invalid workspace identity.")
    team = team_data.get("id") or record.get("workspace_id")
    if team != config["workspace_id"]:
        raise AuthError("The Slack account belongs to a different workspace. Choose the expected workspace.",
                        code="wrong_workspace")
    record.update(workspace_id=team, user_id=token.get("id") or record.get("user_id"),
                  workspace_name=team_data.get("name") or record.get("workspace_name"))
    return token


def _token_lifetime(value):
    try:
        return time.time() + max(0, int(value))
    except (TypeError, ValueError) as exc:
        raise AuthError("The provider returned an invalid authorization lifetime.") from exc


def token_record(config, response, *, previous=None):
    record = dict(previous or {})
    token = _slack_record(config, response, record) if config["provider"] == "slack" else response
    access_token = token.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        raise AuthError("The provider returned no usable account authorization.")
    record.update(provider=config["provider"], origin=config["origin"], client_id=config["client_id"],
                  access_token=access_token, connected_at=time.time())
    if token.get("scope"):
        record["scopes"] = str(token["scope"]).replace(",", " ").split()
    if token.get("expires_in"):
        record["expires_at"] = _token_lifetime(token["expires_in"])
    if token.get("refresh_token"):
        record["refresh_token"] = token["refresh_token"]
    return record


def verify_record(config, credential, *, transport=request_json):
    token = credential["access_token"]
    if config["provider"] == "slack":
        identity = transport("https://slack.com/api/auth.test", token=token, form={})
        if identity.get("team_id") != config["workspace_id"]:
            raise AuthError("Slack signed in to a different workspace.", code="wrong_workspace")
        if credential.get("user_id") and credential["user_id"] != identity.get("user_id"):
            raise AuthError("Slack returned inconsistent account identity.", code="wrong_user")
        credential.update(user_id=identity.get("user_id"), username=identity.get("user"),
                          workspace_name=identity.get("team"), workspace_url=identity.get("url"))
        _check_slack_scopes(config, credential)
    else:
        identity = transport(config["origin"] + "/api/v4/users/me", token=token)
        credential.update(user_id=identity.get("id"), username=identity.get("username"),
                          email=identity.get("email"), roles=identity.get("roles", ""),
                          is_admin="system_admin" in identity.get("roles", "").split())
    if not credential.get("user_id"):
        raise AuthError("The provider did not verify the signed-in account.")
    return credential


def _check_slack_scopes(config, credential):
    granted = set(credential.get("scopes", []))
    required = set(config["scopes"])
    if required - granted:
        raise AuthError("Slack did not grant all read permissions required for messages and attachments. Connect again.",
                        code="missing_scope")


def finish_attempt(attempt, state, code, error=None, *, transport=request_json):
    form = attempt.claim(state, code, error)
    response = transport(attempt.config["token_url"], form=form)
    credential = token_record(attempt.config, response)
    return verify_record(attempt.config, credential, transport=transport)


def refresh_record(config, credential, *, transport=request_json, persist=None):
    refresh_token = credential.get("refresh_token")
    if config["provider"] != "slack" or not refresh_token:
        raise AuthError("Please connect your account again to continue.", code="reauth_required")
    form = {"grant_type": "refresh_token", "client_id": config["client_id"],
            "refresh_token": refresh_token}
    response = transport(config["token_url"], form=form)
    renewed = token_record(config, response, previous=credential)
    # Slack consumes the old refresh grant before identity verification can run.
    # Keep the new grant durable but unavailable to callers until it is verified.
    renewed.update(user_id=credential["user_id"], verification_pending=True)
    if persist is not None:
        persist(renewed)
    verified = verify_record(config, renewed, transport=transport)
    verified.pop("verification_pending", None)
    return verified
