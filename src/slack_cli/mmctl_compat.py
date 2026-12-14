"""Prove the narrow existing-user index defect in the pinned mmctl validator.

Mattermost v12.1.1 commands/import.go indexes existing users by Nickname while
importer/validate.go resolves references by Username. Native shape, channel and
attachment validation still runs before/after these reference checks. Preserve
its complete report and independently verify every affected user reference.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import zipfile

from .migration_common import MigrationError, digest_file, require

ERROR_FIELDS = {"archive_name", "file_name", "current_line", "total_lines", "field_name", "error"}
USERNAME = re.compile(r'[a-z][a-z0-9._-]{2,63}\Z')
UNKNOWN = re.compile(r'reference to unknown user "([a-z][a-z0-9._-]{2,63})"\Z')
REFERENCE = re.compile(r'(post\.user|direct_post\.user|direct_channel\.members\[(\d+)\]|direct_post\.channel_members\[(\d+)\])\Z')


def _check(condition, reason):
    require(condition, "validation_failed", reason=reason)


def _binary_identity(binary, server_version):
    from .mmctl import BUILDS
    _check(server_version == "12.1.1", "compatibility_version_not_supported")
    actual = digest_file(binary)
    _check(actual in {build[2] for build in BUILDS["12.1.1"].values()},
           "compatibility_requires_pinned_mmctl")
    return actual


def _errors(summary, archive):
    result = {}
    _check(isinstance(summary.get("errors"), list) and bool(summary["errors"]), "missing_native_errors")
    _check(Path(summary.get("file_name", "")).resolve() == archive.resolve(), "native_report_archive_mismatch")
    for error in summary["errors"]:
        _check(isinstance(error, dict) and set(error) == ERROR_FIELDS, "unrecognized_native_error_shape")
        number = error["current_line"]
        _check(type(number) is int and 1 <= number <= summary["total_lines"], "native_error_line_mismatch")
        _check(type(error["total_lines"]) is int and error["total_lines"] == summary["total_lines"],
               "native_error_count_mismatch")
        _check(error["archive_name"] == archive.name and error["file_name"] == "import.jsonl",
               "native_error_file_mismatch")
        name = UNKNOWN.fullmatch(error["error"]) if isinstance(error["error"], str) else None
        field = REFERENCE.fullmatch(error["field_name"]) if isinstance(error["field_name"], str) else None
        _check(name is not None and field is not None, "unrecognized_native_error")
        key = (number, error["field_name"])
        _check(key not in result, "duplicate_native_error")
        result[key] = name[1]
    return result


def _name(value):
    _check(isinstance(value, str) and USERNAME.fullmatch(value), "invalid_native_user_reference")
    return value


def _post_names(post):
    _check(isinstance(post, dict), "invalid_native_post")
    names = {_name(post.get("user"))}
    reactions = post.get("reactions", [])
    replies = post.get("replies", [])
    _check(isinstance(reactions, list) and isinstance(replies, list), "invalid_native_post_references")
    for reaction in reactions:
        _check(isinstance(reaction, dict), "invalid_native_reaction")
        names.add(_name(reaction.get("user")))
    for reply in replies:
        names.update(_post_names(reply))
    return names


def _row_references(row):
    kind = row.get("type")
    _check(kind in ("post", "direct_post", "direct_channel"), "unrecognized_native_reference_record")
    body = row.get(kind)
    _check(isinstance(body, dict), "invalid_native_reference_record")
    fields, names = {}, set()
    if kind != "direct_channel":
        names.update(_post_names(body))
        fields[kind + ".user"] = body["user"]
    list_field = {"direct_channel": "members", "direct_post": "channel_members"}.get(kind)
    if list_field:
        members = body.get(list_field)
        _check(isinstance(members, list), "invalid_native_members")
        for index, member in enumerate(members):
            names.add(_name(member))
            fields[kind + "." + list_field + "[" + str(index) + "]"] = member
    _check("participants" not in body and "favorited_by" not in body, "unsupported_native_reference_shape")
    return fields, names


def _native_rows(archive, errors, identities, total):
    wanted = {number for number, _ in errors}
    rows, definitions, count = {}, set(), 0
    with zipfile.ZipFile(archive) as bundle:
        _check(bundle.namelist().count("import.jsonl") == 1, "ambiguous_native_jsonl")
        with bundle.open("import.jsonl") as stream:
            while raw := stream.readline(64 * 1024 * 1024 + 1):
                _check(len(raw) <= 64 * 1024 * 1024, "native_jsonl_line_too_large")
                count += 1
                row = json.loads(raw)
                _check(isinstance(row, dict), "invalid_native_record")
                if row.get("type") == "user":
                    definitions.add(_new_definition(row, identities))
                if count in wanted:
                    rows[count] = _row_references(row)
    _check(count == total and set(rows) == wanted, "native_line_count_mismatch")
    return rows, definitions


def _new_definition(row, identities):
    body = row.get("user")
    _check(isinstance(body, dict), "invalid_native_user_definition")
    name = _name(body.get("username"))
    planned = identities.get(name, {})
    _check(planned.get("new") is True and body.get("email") == planned.get("email"),
           "native_user_definition_not_new")
    return name


def _verified_user(client, planned):
    identifier = planned.get("id", "")
    _check(isinstance(identifier, str) and re.fullmatch(r"[a-z0-9]{26}", identifier),
           "existing_user_id_not_pinned")
    try:
        actual = client.request("GET", "/users/" + identifier)
    except MigrationError as error:
        raise MigrationError("validation_failed", reason="existing_user_lookup_failed") from error
    _check(isinstance(actual, dict) and actual.get("id") == identifier
           and actual.get("username") == planned["username"], "existing_user_identity_changed")
    _check(type(actual.get("delete_at")) is int and actual["delete_at"] >= 0
           and bool(actual["delete_at"]) == planned.get("disabled"), "existing_user_status_changed")
    _check(actual.get("email", "").casefold() == planned.get("email", "").casefold(),
           "existing_user_email_changed")
    return {"id": identifier, "username": actual["username"], "disabled": bool(actual["delete_at"])}


def _prove_references(rows, errors, identities, definitions, client):
    references = set()
    for (number, field), name in errors.items():
        fields, names = rows[number]
        _check(fields.get(field) == name, "native_error_reference_mismatch")
        _check(identities.get(name, {}).get("new") is False, "native_error_is_not_existing_user")
        references.update(names)
    _check(references <= identities.keys(), "unmapped_native_reference")
    new = {name for name in references if identities[name].get("new") is True}
    _check(new <= definitions, "new_native_reference_not_defined")
    verified = [_verified_user(client, identities[name]) for name in sorted(references - new)]
    return verified, sorted(new)


def verify_existing_references(summary, archive, client, users, *, server_version, binary):
    """Return evidence without rewriting the native errors or the submitted ZIP."""
    fingerprint = _binary_identity(binary, server_version)
    archive = Path(archive)
    errors = _errors(summary, archive)
    identities = {user["username"]: user for user in users.values()}
    _check(len(identities) == len(users), "ambiguous_native_identity_map")
    try:
        rows, definitions = _native_rows(archive, errors, identities, summary["total_lines"])
    except (OSError, ValueError, zipfile.BadZipFile) as error:
        if isinstance(error, MigrationError):
            raise
        raise MigrationError("validation_failed", reason="native_bundle_unreadable") from error
    config = client.request("GET", "/config/client?format=old")
    _check(config.get("Version") == server_version, "native_target_version_changed")
    verified, new = _prove_references(rows, errors, identities, definitions, client)
    return {"kind": "mmctl_12_1_1_existing_username_index", "server_version": server_version,
            "mmctl_sha256": fingerprint, "matched_errors": len(errors), "affected_lines": len(rows),
            "verified_existing_users": verified, "validated_new_references": new}
