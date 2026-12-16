"""Resumable native imports with explicit completed-upload evidence."""
from __future__ import annotations

import json
import re
from pathlib import Path

from .migration_common import MigrationError, digest_file, require, save_json

CHUNK_SIZE = 8 * 1024 * 1024


def _identifier(value):
    return isinstance(value, str) and re.fullmatch(r"[a-z0-9]{26}", value)


def _session(session, binding, identifier=None):
    require(isinstance(session, dict), "upload_session_mismatch")
    require(session.get("user_id") == binding.get("operator_id"),
            "upload_session_owner_mismatch")
    require(_identifier(session.get("id"))
            and (identifier is None or session["id"] == identifier)
            and session.get("type") == "import"
            and session.get("filename") == binding["filename"]
            and type(session.get("file_size")) is int
            and session["file_size"] == binding["bytes"]
            and not session.get("channel_id"), "upload_session_mismatch")
    require(type(session.get("file_offset")) is int
            and 0 <= session["file_offset"] <= binding["bytes"], "upload_offset_invalid")
    return session


def _file_info(info, binding):
    require(isinstance(info, dict)
            and _identifier(info.get("id"))
            and info.get("user_id") == binding.get("operator_id")
            and info.get("name") == binding["filename"]
            and type(info.get("size")) is int and info["size"] == binding["bytes"]
            and not info.get("channel_id")
            and not info.get("post_id")
            and type(info.get("delete_at")) is int and info["delete_at"] == 0,
            "upload_completion_mismatch")
    return {key: info[key] for key in ("id", "user_id", "name", "size", "channel_id", "delete_at")}


def _active_jobs(client, name):
    jobs = client.request("GET", "/jobs/type/import_process?page=0&per_page=100")
    require(isinstance(jobs, list), "invalid_mattermost_page")
    matches = [job for job in jobs if job.get("data", {}).get("import_file") == name
               and job.get("status") in ("pending", "in_progress", "success")]
    require(len(matches) <= 1, "multiple_native_import_jobs")
    return matches


def _completed_available(client, state, name, binding):
    _file_info(state["file_info"], binding)
    imports = client.request("GET", "/imports")
    require(isinstance(imports, list) and all(isinstance(item, str) for item in imports),
            "invalid_mattermost_import_inventory")
    return name in imports or bool(_active_jobs(client, name))


def _retire(checkpoint, state, progress):
    # A vanished session is not proof of completion. Keep its evidence and
    # upload a new bound copy; never submit the unconfirmed old import name.
    target = checkpoint.with_name("unconfirmed-upload-" + state["id"] + ".json")
    save_json(target, state)
    checkpoint.unlink()
    if progress:
        progress({"stage": "upload", "status": "running",
                  "message": "The previous upload could not be confirmed; uploading a new copy",
                  "receipt": str(target)})


def _saved_session(client, checkpoint, state, binding, progress):
    require(isinstance(state, dict) and state.get("binding") == binding,
            "upload_checkpoint_mismatch")
    require(_identifier(state.get("id")), "upload_checkpoint_mismatch")
    name = state["id"] + "_" + binding["filename"]
    if "file_info" in state:
        if _completed_available(client, state, name, binding):
            return name
    else:
        try:
            return _session(client.request("GET", "/uploads/" + state["id"]),
                            binding, state["id"])
        except MigrationError as error:
            if error.code != "mattermost_api_error" or error.details.get("status") != 404:
                raise
        require(not _active_jobs(client, name), "upload_completion_unverified",
                upload_id=state["id"])
    _retire(checkpoint, state, progress)
    return None


def _begin(client, checkpoint, binding, progress):
    if checkpoint.exists():
        state = json.loads(checkpoint.read_text())
        resumed = _saved_session(client, checkpoint, state, binding, progress)
        if resumed is not None:
            return resumed
    session = _session(client.request("POST", "/uploads", {
        "type": "import", "filename": binding["filename"], "file_size": binding["bytes"],
    }), binding)
    save_json(checkpoint, {"id": session["id"], "binding": binding})
    return session


def _progress(callback, binding, offset):
    if callback:
        callback({"stage": "upload", "message": "Uploading native Mattermost archive",
                  "completed": offset, "total": binding["bytes"], "status": "running"})


def _send(client, source, session, binding, progress):
    source.seek(session["file_offset"])
    chunk = source.read(min(CHUNK_SIZE, binding["bytes"] - session["file_offset"]))
    require(chunk or session["file_offset"] == binding["bytes"], "upload_offset_invalid")
    info = client.request("POST", "/uploads/" + session["id"], chunk, raw=True)
    expected = session["file_offset"] + len(chunk)
    if info is not None:
        require(expected == binding["bytes"], "upload_completion_mismatch")
        return _file_info(info, binding), None
    require(expected < binding["bytes"], "upload_completion_unverified",
            upload_id=session["id"])
    updated = _session(client.request("GET", "/uploads/" + session["id"]),
                       binding, session["id"])
    require(updated["file_offset"] == expected, "upload_did_not_advance")
    _progress(progress, binding, expected)
    return None, updated


def upload(client, path, checkpoint, progress=None, binding=None):
    path, checkpoint = Path(path), Path(checkpoint)
    binding = {**(binding or {}), "origin": client.origin, "sha256": digest_file(path),
               "bytes": path.stat().st_size, "filename": path.name}
    require(bool(binding.get("operator_id")) and binding["bytes"] > 0,
            "upload_binding_invalid")
    session = _begin(client, checkpoint, binding, progress)
    if isinstance(session, str):
        return session
    identifier = session["id"]
    with path.open("rb") as source:
        while True:
            info, session = _send(client, source, session, binding, progress)
            if info is not None:
                break
    require(path.stat().st_size == binding["bytes"]
            and digest_file(path) == binding["sha256"], "upload_source_changed")
    save_json(checkpoint, {"id": identifier, "binding": binding, "file_info": info})
    _progress(progress, binding, binding["bytes"])
    return identifier + "_" + path.name
