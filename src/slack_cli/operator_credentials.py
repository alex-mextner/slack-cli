"""Bounded, minimal OAuth credential packets carried only over a private pipe."""
from __future__ import annotations

import json
import re

from .auth_config import canonical_origin
from .migration_common import MigrationError, require

MAX_PACKET = 16384
FIELDS = frozenset(("schema_version", "provider", "origin", "user_id", "access_token"))


def validate_credential(value):
    require(isinstance(value, dict) and set(value) == FIELDS, "operator_credential_invalid")
    require(type(value["schema_version"]) is int and value["schema_version"] == 1,
            "operator_credential_invalid")
    require(value["provider"] == "mattermost", "operator_credential_invalid")
    require(isinstance(value["user_id"], str)
            and re.fullmatch(r"[a-z0-9]{26}", value["user_id"]), "operator_credential_invalid")
    token = value["access_token"]
    require(isinstance(token, str) and 1 <= len(token) <= 8192
            and all(33 <= ord(char) <= 126 for char in token), "operator_credential_invalid")
    try:
        origin = canonical_origin(value["origin"])
    except (ValueError, TypeError, RuntimeError):
        raise MigrationError("operator_credential_invalid") from None
    require(origin == value["origin"], "operator_credential_invalid")
    return dict(value)


def encode_credential(profile):
    value = {key: profile.get(key) for key in FIELDS}
    value["schema_version"] = 1
    packet = (json.dumps(validate_credential(value), separators=(",", ":")) + "\n").encode()
    require(len(packet) <= MAX_PACKET, "operator_credential_invalid")
    return packet


def read_credential(stream):
    require(not stream.isatty(), "operator_credential_pipe_required")
    raw = stream.read(MAX_PACKET + 1)
    require(len(raw) <= MAX_PACKET, "operator_credential_invalid")
    try:
        value = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        raise MigrationError("operator_credential_invalid") from None
    return validate_credential(value)
