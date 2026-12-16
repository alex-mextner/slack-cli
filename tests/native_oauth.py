"""Real public PKCE OAuth grants for the disposable native CI server only.

Mattermost v12.1.1 server/channels/web/oauth.go defines the version-independent
consent, exchange and deauthorization routes used here. No database/session
fabrication or personal-access-token creation is involved.
"""
from __future__ import annotations

from contextlib import contextmanager
import io
import json
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request

from slack_cli.auth_config import canonical_origin
from slack_cli.auth_oauth import OAuthAttempt, token_record
from slack_cli.migration_common import MigrationError
from slack_cli.mm_api import Mattermost
from slack_cli.operator_auth import borrowed_session
from slack_cli.operator_credentials import encode_credential, read_credential

CALLBACK = "http://localhost:53682/oauth/mattermost/callback"
LIMIT = 1024 * 1024


def _loopback(origin):
    address = urlsplit(origin)
    assert address.scheme == "http" and address.hostname == "127.0.0.1", (
        "native OAuth fixture requires the isolated IPv4 loopback listener"
    )
    assert not address.username and not address.password
    assert not address.query and not address.fragment and address.path in ("", "/")
    assert address.port is not None and 1 <= address.port <= 65535
    return address.port


def _post(client, path, *, payload=None, form=None, authenticated=True):
    _loopback(client.origin)
    assert path in ("/oauth/authorize", "/oauth/access_token", "/oauth/deauthorize")
    headers = {"Accept": "application/json", "User-Agent": "glide-slack-cli/0.2.0"}
    if authenticated:
        headers["Authorization"] = "Bearer " + client.token
    if form is None:
        body = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    else:
        body = urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    request = Request(client.origin + path, data=body, headers=headers, method="POST")
    try:
        with client.opener.open(request, timeout=30) as response:
            raw = response.read(LIMIT + 1)
    except HTTPError as error:
        raise AssertionError("native OAuth endpoint returned HTTP " + str(error.code)) from None
    assert len(raw) <= LIMIT, "native OAuth response exceeded the fixture bound"
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeError):
        raise AssertionError("native OAuth endpoint returned invalid JSON") from None
    assert isinstance(value, dict), "native OAuth response must be an object"
    return value


def _create_app(admin, owner):
    app = admin.request("POST", "/oauth/apps", {
        "name": "Glide Slack Migration native acceptance",
        "description": "Disposable native OAuth acceptance fixture",
        "homepage": "https://github.com/alex-mextner/slack-cli",
        "callback_urls": [CALLBACK], "is_public": True, "is_trusted": False,
    })
    app_id = app["id"]
    try:
        actual = admin.request("GET", "/oauth/apps/" + app_id)
        assert actual["creator_id"] == owner["id"]
        assert actual["client_secret"] == "", "native fixture app must be public"
        assert actual["is_trusted"] is False, "native fixture must require ordinary consent"
        assert actual["callback_urls"] == [CALLBACK]
        return app_id
    except BaseException:
        admin.request("DELETE", "/oauth/apps/" + app_id)
        raise


def _authorize(admin, owner, declared_origin, app_id):
    config = {
        "ready": True, "provider": "mattermost", "client_id": app_id,
        "origin": declared_origin, "redirect_uri": CALLBACK,
        "authorize_url": admin.origin + "/oauth/authorize",
        "token_url": admin.origin + "/oauth/access_token", "scopes": ["user"],
    }
    attempt = OAuthAttempt(config)
    parameters = parse_qs(urlsplit(attempt.url).query, strict_parsing=True)
    request = {key: values[0] for key, values in parameters.items()}
    assert request["code_challenge_method"] == "S256"
    response = _post(admin, "/oauth/authorize", payload=request)
    callback = urlsplit(response["redirect"])
    expected = urlsplit(CALLBACK)
    assert (callback.scheme, callback.netloc, callback.path) == (
        expected.scheme, expected.netloc, expected.path)
    assert not callback.fragment
    query = parse_qs(callback.query, strict_parsing=True)
    assert len(query.get("state", [])) == len(query.get("code", [])) == 1
    form = attempt.claim(query["state"][0], query["code"][0])
    assert "client_secret" not in form
    response = _post(admin, "/oauth/access_token", form=form, authenticated=False)
    assert response.get("token_type", "").lower() == "bearer"
    record = token_record(config, response)
    record["user_id"] = owner["id"]
    credential = read_credential(io.BytesIO(encode_credential(record)))
    assert_live(admin.origin, credential, owner)
    return credential


def assert_live(origin, credential, owner):
    user = Mattermost(origin, credential["access_token"]).me()
    assert user["id"] == credential["user_id"] == owner["id"]
    assert user["email"] == owner["email"] and user["delete_at"] == 0
    assert "system_admin" in user["roles"].split()


def _assert_revoked(origin, credential):
    try:
        Mattermost(origin, credential["access_token"]).me()
    except MigrationError as error:
        assert error.code == "mattermost_api_error" and error.details.get("status") == 401
        return
    raise AssertionError("fixture-owned OAuth grant survived explicit revocation")


@contextmanager
def public_oauth_profile(admin, owner, declared_origin):
    _loopback(admin.origin)
    declared_origin = canonical_origin(declared_origin)
    settings = admin.request("GET", "/config")["ServiceSettings"]
    assert settings["EnableOAuthServiceProvider"] is True
    assert settings["SiteURL"].rstrip("/") == declared_origin
    app_id = _create_app(admin, owner)
    credential = None
    proof = {"public_client": True, "untrusted_consent": True,
             "grant": "authorization_code", "pkce": "S256"}
    try:
        credential = _authorize(admin, owner, declared_origin, app_id)
        proof["immutable_owner_verified"] = True
        yield credential, proof
    finally:
        try:
            _post(admin, "/oauth/deauthorize", payload={"client_id": app_id})
            if credential is not None:
                _assert_revoked(admin.origin, credential)
                proof["owned_grant_revoked_at_cleanup"] = True
        finally:
            try:
                admin.request("DELETE", "/oauth/apps/" + app_id)
            finally:
                if credential is not None:
                    credential.clear()


@contextmanager
def preserved_borrowed_session(origin, owner, credential):
    client = None
    try:
        with borrowed_session(_loopback(origin), owner["email"],
                              credential["origin"], credential) as client:
            yield client
    finally:
        if client is not None:
            assert client.token is None, "borrowed session retained its local token"
        assert_live(origin, credential, owner)
