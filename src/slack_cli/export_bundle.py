"""Streaming, self-contained v2 archive publication and content checksums."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import tempfile
import zipfile

from .export_records import encode
from .migration_common import digest_file


class Bundle:
    def __init__(self, archive, progress):
        self.archive = archive
        self.progress = progress
        self.checksums = {}

    def chunks(self, name, chunks):
        digest = hashlib.sha256()
        with self.archive.open(name, "w", force_zip64=True) as stream:
            for chunk in chunks:
                self.progress.check()
                raw = chunk if isinstance(chunk, bytes) else chunk.encode("utf-8")
                digest.update(raw)
                stream.write(raw)
        self.checksums[name] = digest.hexdigest()
        return digest.hexdigest()

    def json(self, name, value):
        self.chunks("slack-archive/" + name, [encode(value)])

    def json_array(self, name, rows, *, prefix="[", suffix="]"):
        def chunks():
            yield prefix
            separator = ""
            for row in rows:
                yield separator + encode(row)
                separator = ","
            yield suffix
        self.chunks("slack-archive/" + name, chunks())

    def json_lines(self, name, rows):
        self.chunks("slack-archive/" + name, (encode(row) + "\n" for row in rows))

    def binary(self, name, source, expected):
        if source.is_symlink():
            raise ValueError("archive source must not be a symbolic link")
        with source.open("rb") as stream:
            result = self.chunks(name, iter(lambda: stream.read(1024 * 1024), b""))
        if result != expected:
            raise RuntimeError("attachment changed while packaging; saved export can be resumed")


def archive_conversations(state):
    for conversation in state.conversations():
        conversation["archive_unique_message_count"] = state.count(
            "messages", " WHERE channel=?", (conversation["id"],))
        yield conversation


def summary(state, binding, cutoff):
    connection = state.connection
    issue_counts = {row[0]: row[1] for row in connection.execute(
        "SELECT kind,COUNT(*) FROM issues GROUP BY kind ORDER BY kind")}
    available = state.count("files", " WHERE json_extract(result,'$.available')=1")
    total = state.count("files")
    size = connection.execute(
        "SELECT COALESCE(SUM(json_extract(result,'$.bytes')),0) FROM files").fetchone()[0]
    references = connection.execute(
        "SELECT COALESCE(SUM(json_array_length(data,'$.files')),0) FROM messages").fetchone()[0]
    return {
        "format": "slack-connector-text-archive", "format_version": 2,
        "source": "official Slack Web API (user OAuth)",
        "workspace": {"id": binding["workspace"], "domain": binding["origin"]},
        "self": {"id": binding["owner"]}, "scope": binding["scope"],
        **({"selected_channels": binding["channels"]} if "channels" in binding else {}),
        "snapshot_cutoff_ts": cutoff,
        "started_at": state.get_meta("created_at"),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "message_count": state.count("messages"),
        "thread_replies": state.count("messages", " WHERE is_reply=1"),
        "history_thread_cache_count": connection.execute(
            "SELECT COUNT(*) FROM jobs WHERE key LIKE 'thread:%' "
            "AND json_extract(data,'$.completed_via')='history_cache' "
            "AND json_extract(data,'$.done')=1").fetchone()[0],
        "conversation_count": state.count("conversations"),
        "user_count": state.count("actors"),
        "file_references": references,
        "binary_attachments_downloaded": available == total,
        "attachment_files_total": total, "attachment_files_available": available,
        "attachment_files_unavailable": total - available, "attachment_bytes": size,
        "export_state": "complete_with_exceptions" if issue_counts else "complete",
        "exception_count": state.count("issues"),
        "exceptions_path": "slack-archive/exceptions.jsonl",
        "exceptions_by_kind": issue_counts,
        "source_revision_count": state.count("revisions"),
        "limitations": [
            "Includes history visible to this user grant, including archived conversations returned by Slack.",
            "Slack retention, deleted content, inaccessible conversations, and external files cannot be recovered.",
            "The cutoff limits message creation times; Slack supplies live edits, reactions and memberships, not an atomic historical snapshot.",
            "Reaction counts can exceed the actor IDs exposed by Slack, even with reactions.get full=true.",
            "Downloadable Canvas HTML retains source metadata and explicit representation provenance; its external resource references are not fetched.",
            "Native Slack video clips retain source metadata and a verified MP4 rendition; these bytes may differ from the original upload.",
        ],
    }


def populate(bundle, state, manifest):
    bundle.json_lines("messages.jsonl", state.json_rows("messages"))
    bundle.json_array("users.json", state.json_rows("actors"))
    bundle.json_array("conversations.json", archive_conversations(state))
    bundle.json_array("attachments.json", state.json_rows("files"),
                      prefix='{"schema_version":1,"files":[', suffix="]}")
    bundle.json_lines("exceptions.jsonl", state.json_rows("issues"))
    bundle.json_lines("revisions.jsonl", state.json_rows("revisions"))
    for item in state.json_rows("files"):
        if item["available"]:
            bundle.binary(item["path"], state.path / "files" / (item["file_id"] + ".bin"), item["sha256"])
    emoji = state.get_meta("emoji_assets") or {}
    bundle.json("emoji.json", {"schema_version": 1, "emoji": list(emoji.values()),
                               "source_catalog": state.get_meta("emoji") or {}})
    for name, item in emoji.items():
        if item.get("available") and item.get("path"):
            source = state.path / "emoji" / (hashlib.sha256(name.encode()).hexdigest() + ".bin")
            bundle.binary(item["path"], source, item["sha256"])
    bundle.json("manifest.json", manifest)
    bundle.json("checksums.json", {"algorithm": "sha256", "members": dict(bundle.checksums)})


def publish(state, binding, cutoff, output, progress):
    manifest = summary(state, binding, cutoff)
    progress.emit("packaging", messages=manifest["message_count"], files=manifest["attachment_files_available"])
    descriptor, temporary = tempfile.mkstemp(prefix=".slack-export-", suffix=".zip", dir=output.parent)
    os.close(descriptor)
    temporary = Path(temporary)
    try:
        with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as archive:
            populate(Bundle(archive, progress), state, manifest)
        with temporary.open("rb") as stream:
            os.fsync(stream.fileno())
        digest = digest_file(temporary, progress)
        progress.check()
        os.link(temporary, output)
        output.chmod(0o600)
    finally:
        temporary.unlink(missing_ok=True)
    report = {"archive": str(output), "sha256": digest, "state_dir": str(state.path),
              "messages": manifest["message_count"], "replies": manifest["thread_replies"],
              "conversations": manifest["conversation_count"], "file_references": manifest["file_references"],
              "attachment_files_total": manifest["attachment_files_total"],
              "attachment_files_available": manifest["attachment_files_available"],
              "attachment_files_unavailable": manifest["attachment_files_unavailable"],
              "export_state": manifest["export_state"], "exception_count": manifest["exception_count"],
              "snapshot_cutoff_ts": cutoff, "manifest": manifest}
    with state.transaction():
        state.set_meta("published", report)
    progress.emit("complete", messages=report["messages"], files=report["attachment_files_available"],
                  exception_count=report["exception_count"])
    return report
