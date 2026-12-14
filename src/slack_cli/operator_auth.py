"""Ordinary, short-lived owner authentication for the managed loopback listener."""

from __future__ import annotations
from contextlib import contextmanager
import http.client
import json
import os
from pathlib import Path
import re
import shlex
import stat
from .migration_common import require, MigrationError
from .mm_api import Mattermost

LIMIT = 1024 * 1024


def declared_owner(environment):
    values = dict(
        item.split("=", 1) for item in shlex.split(environment) if "=" in item
    )
    template = Path(values.get("CHATAPP_CONFIG_TEMPLATE", ""))
    require(str(template).startswith("/nix/store/"), "managed_owner_template_missing")
    require(
        template.is_file() and template.stat().st_size <= LIMIT,
        "managed_owner_template_invalid",
    )
    settings = json.loads(template.read_text()).get("ServiceSettings", {})
    match = re.fullmatch(
        r"127\.0\.0\.1:([0-9]{1,5})", settings.get("ListenAddress", "")
    )
    require(
        match is not None and 1 <= int(match.group(1)) <= 65535,
        "managed_owner_listener_invalid",
    )
    email = values.get("CHATAPP_OWNER_EMAIL", "")
    password_file = values.get("CHATAPP_OWNER_PASSWORD_FILE", "")
    require(
        email and password_file.startswith("/run/secrets/"),
        "managed_owner_credential_missing",
    )
    return int(match.group(1)), email, Path(password_file)


def _password(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor) as stream:
        mode = os.fstat(stream.fileno())
        require(stat.S_ISREG(mode.st_mode), "managed_owner_credential_invalid")
        value = stream.read(8193).strip()
    require(value and len(value) <= 8192, "managed_owner_credential_invalid")
    return value


def _login(client, email, password):
    from urllib.parse import urlsplit

    address = urlsplit(client.origin)
    connection = http.client.HTTPConnection(address.hostname, address.port, timeout=30)
    try:
        body = json.dumps({"login_id": email, "password": password}).encode()
        connection.request(
            "POST",
            "/api/v4/users/login",
            body,
            {"Content-Type": "application/json", "User-Agent": "glide-slack-cli/0.2.0"},
        )
        response = connection.getresponse()
        if response.status == 200:
            client.token = response.getheader("Token")
        content = response.read(LIMIT + 1)
        require(
            response.status == 200, "managed_owner_login_failed", status=response.status
        )
        require(len(content) <= LIMIT, "mattermost_response_too_large")
        user = json.loads(content)
        require(
            client.token
            and not user.get("delete_at")
            and "system_admin" in user.get("roles", "").split(),
            "managed_owner_not_active_admin",
        )
        require(
            user.get("email", "").casefold() == email.casefold(),
            "managed_owner_identity_mismatch",
        )
        return user
    finally:
        connection.close()


@contextmanager
def owner_session(port, email, password_file):
    require(type(port) is int and 1 <= port <= 65535, "managed_owner_listener_invalid")
    client = Mattermost("http://127.0.0.1:" + str(port))
    try:
        _login(client, email, _password(password_file))
        yield client
    finally:
        if client.token:
            try:
                client.request("POST", "/users/logout", {})
            finally:
                client.token = None
