"""Bind custom emoji to content-scoped names and verify destination image bytes."""
from __future__ import annotations

import hashlib
from pathlib import PurePosixPath
import re
from urllib.parse import quote

from .import_emoji import emoji_assets
from .migration_common import MigrationError, canonical, require


def _target_name(workspace, source):
    identity = canonical([workspace, source["name"], source["sha256"]])
    suffix = hashlib.sha256(identity.encode()).hexdigest()[:24]
    workspace_part = re.sub(r"[^a-z0-9]", "_", workspace.lower())[:12]
    prefix = "slack_" + workspace_part + "_"
    room = 64 - len(prefix) - len(suffix) - 1
    return prefix + source["name"][:room] + "_" + suffix


def _expected_asset(workspace, source):
    data = source["data"]
    require(isinstance(data, bytes), "emoji_image_format")
    require(hashlib.sha256(data).hexdigest() == source["sha256"], "emoji_digest_mismatch")
    name = _target_name(workspace, source)
    return {**source, "name": name, "source_name": source["name"],
            "path": "emoji/" + name + "/" + PurePosixPath(source["path"]).name}


def _lookup(client, name):
    try:
        row = client.request("GET", "/emoji/name/" + quote(name, safe=""))
    except MigrationError as error:
        if error.details.get("status") == 404:
            return None
        raise
    require(isinstance(row, dict) and row.get("name") == name,
            "destination_emoji_identity_mismatch", name=name)
    require(isinstance(row.get("id"), str) and re.fullmatch(r"[a-z0-9]{26}", row["id"]),
            "destination_emoji_identity_mismatch", name=name)
    require(not row.get("delete_at"), "destination_emoji_deleted", name=name)
    return row


def _matching_image(client, asset, row, error_code):
    try:
        observed = client.binary_digest("/emoji/" + row["id"] + "/image", len(asset["data"]))
    except MigrationError as error:
        if error.code == "destination_attachment_size_mismatch":
            raise MigrationError(error_code, name=asset["name"]) from error
        raise
    require(observed == asset["sha256"], error_code, name=asset["name"])


def _source_catalog(archive):
    if not hasattr(archive, "emoji_assets"):
        archive.emoji_assets, archive.emoji_aliases = emoji_assets(archive)
    return archive.emoji_assets, dict(getattr(archive, "emoji_aliases", {}))


def scoped_catalog(archive):
    """The archive's emoji under their workspace-scoped names, and the alias map for text.

    Pure: the names depend only on the workspace, the emoji name and its image, so the
    offline bundle writer and the live importer give the same source emoji the same name.
    """
    sources, aliases = _source_catalog(archive)
    expected = [_expected_asset(archive.workspace, source)
                for source in sorted(sources, key=lambda item: item["name"])]
    aliases.update({asset["source_name"]: asset["name"] for asset in expected})
    return expected, aliases


def prepare_emoji(client, archive):
    """Read-only preflight; only absent content-scoped images enter native writes."""
    expected, aliases = scoped_catalog(archive)
    missing = []
    for asset in expected:
        row = _lookup(client, asset["name"])
        if row is None:
            missing.append(asset)
        else:
            _matching_image(client, asset, row, "destination_emoji_conflict")
    archive.expected_emoji_assets = expected
    archive.target_emoji_assets = missing
    archive.emoji_aliases = aliases
    return {"missing_count": len(missing), "reused_count": len(expected) - len(missing),
            "source_count": len(expected), "mapping": aliases}


def verify_emoji(client, archive):
    """Read every expected original image, including materialized custom aliases."""
    require(hasattr(archive, "expected_emoji_assets"), "emoji_target_not_prepared")
    expected = archive.expected_emoji_assets
    for asset in expected:
        row = _lookup(client, asset["name"])
        require(row is not None, "destination_emoji_missing", name=asset["name"])
        _matching_image(client, asset, row, "destination_emoji_image_mismatch")
    return {"custom_emoji": len(expected), "emoji_images_hashed": len(expected),
            "emoji_bytes": sum(len(asset["data"]) for asset in expected)}
