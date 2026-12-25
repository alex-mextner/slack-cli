"""Read private Slack archives without extracting untrusted ZIP paths."""

from __future__ import annotations
from collections import defaultdict
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import zipfile
from .migration_common import MigrationError, require, digest_file, timestamp

PREFIX = "slack-archive/"
JSON_LIMIT = 16 * 1024 * 1024
# The whole message inventory is held in memory, so it is bounded like every other
# archive member. The declared size is enforced by the ZIP reader: it never yields more.
MESSAGES_LIMIT = 512 * 1024**2
# The whole history is held in memory while it is planned: measured with 200,000 messages
# (190 MiB of messages.jsonl), the preview peaks at 1.1 GiB and the import at 1.7 GiB. The largest
# archive these limits accept therefore needs about 4.5 GiB.
MESSAGE_COUNT_LIMIT = 500_000
# A row must name its channel, timestamp, text and author, so none is shorter than this.
MIN_MESSAGE_BYTES = 48


def safe_member(name):
    path = PurePosixPath(name)
    return (
        bool(name)
        and not path.is_absolute()
        and ".." not in path.parts
        and "\\" not in name
        and "\x00" not in name
        and not re.match(r"^[A-Za-z]:", name)
    )


def object_record(value, code):
    require(isinstance(value, dict), code)
    return value


def parse_json(data):
    try:
        return json.loads(data)
    except (ValueError, RecursionError):
        raise MigrationError("invalid_archive_json") from None


def read_json(z, name, default=None):
    full = PREFIX + name
    try:
        info = z.getinfo(full)
    except KeyError:
        if default is not None:
            return default
        raise MigrationError("archive_member_missing", member=full) from None
    require(info.file_size <= JSON_LIMIT, "archive_metadata_too_large")
    return parse_json(z.read(info))


class Archive:
    def __init__(self, path, *, allow_incomplete_threads=False):
        self.allow_incomplete_threads = allow_incomplete_threads
        self.thread_diagnostics = []
        self.path = Path(path)
        self.sha256 = digest_file(path)
        self.zip = zipfile.ZipFile(path)
        try:
            self._load()
        except BaseException:
            self.zip.close()
            raise

    def _load(self):
        names = self.zip.namelist()
        require(len(names) == len(set(names)), "duplicate_archive_member")
        require(all(safe_member(name) for name in names), "unsafe_archive_path")
        for info in self.zip.infolist():
            require(
                (info.external_attr >> 16) & 0o170000 != 0o120000, "archive_symlink"
            )
            require(not info.flag_bits & 1, "encrypted_archive_unsupported")
        self.manifest = object_record(
            read_json(self.zip, "manifest.json"), "invalid_archive_manifest"
        )
        require(
            self.manifest.get("format") == "slack-connector-text-archive",
            "unsupported_archive_format",
        )
        require(
            type(self.manifest.get("format_version")) is int
            and self.manifest["format_version"] in (1, 2),
            "unsupported_archive_version"
        )
        self.workspace = object_record(
            self.manifest.get("workspace"), "invalid_archive_workspace"
        ).get("id")
        self.owner = object_record(
            self.manifest.get("self"), "invalid_archive_owner"
        ).get("id")
        require(
            type(self.manifest.get("message_count")) is int
            and self.manifest["message_count"] >= 0,
            "invalid_archive_message_count",
        )
        require(self.manifest["message_count"] <= MESSAGE_COUNT_LIMIT, "archive_messages_too_large",
                count=self.manifest["message_count"], limit=MESSAGE_COUNT_LIMIT)
        require(
            isinstance(self.workspace, str)
            and re.fullmatch(r"T[A-Z0-9]{2,31}", self.workspace),
            "invalid_workspace_id",
        )
        require(
            isinstance(self.owner, str)
            and re.fullmatch(r"[UW][A-Z0-9]{2,31}", self.owner),
            "invalid_archive_owner",
        )
        self.export_state = export_status(self.manifest)
        self.conversations = self._indexed(
            read_json(self.zip, "conversations.json"), "conversation"
        )
        self.users = self._indexed(read_json(self.zip, "users.json"), "user")
        self.files = self._files(read_json(self.zip, "attachments.json", {"files": []}))
        self.messages, self.by_channel = {}, defaultdict(list)
        self._messages()
        self._threads()

    @staticmethod
    def _indexed(rows, kind):
        require(isinstance(rows, list), "invalid_archive_" + kind)
        result = {}
        for row in rows:
            require(
                isinstance(row, dict) and isinstance(row.get("id"), str),
                "invalid_archive_" + kind,
            )
            require(row["id"] not in result, "duplicate_archive_" + kind)
            result[row["id"]] = row
        return result

    def _files(self, document):
        object_record(document, "invalid_attachment_metadata")
        rows = document.get("files", [])
        require(isinstance(rows, list), "invalid_attachment_metadata")
        result = {}
        for row in rows:
            object_record(row, "invalid_attachment_record")
            fid = row.get("file_id")
            require(isinstance(fid, str) and fid, "invalid_attachment_id")
            require(fid not in result, "duplicate_attachment_id")
            require(type(row.get("available", False)) is bool, "invalid_attachment_availability")
            if row.get("available"):
                self._available_attachment(row)
            result[fid] = row
        return result

    def _available_attachment(self, row):
        fid, path = row["file_id"], row.get("path")
        require(
            isinstance(path, str) and path.startswith(PREFIX + "files/") and safe_member(path),
            "unsafe_attachment_path",
        )
        try:
            info = self.zip.getinfo(path)
        except KeyError:
            raise MigrationError("attachment_member_missing", file_id=fid) from None
        require(type(row.get("bytes")) is int and row["bytes"] >= 0, "invalid_attachment_size")
        require(info.file_size == row["bytes"], "attachment_size_mismatch", file_id=fid)
        require(
            isinstance(row.get("sha256"), str)
            and re.fullmatch("[a-f0-9]{64}", row["sha256"]) is not None,
            "invalid_attachment_digest",
        )

    def _messages(self):
        member = PREFIX + "messages.jsonl"
        try:
            info = self.zip.getinfo(member)
        except KeyError:
            raise MigrationError("archive_member_missing", member=member) from None
        require(
            info.file_size <= MESSAGES_LIMIT,
            "archive_messages_too_large",
            bytes=info.file_size,
            limit=MESSAGES_LIMIT,
        )
        expected = self.manifest["message_count"]
        require(
            expected * MIN_MESSAGE_BYTES <= info.file_size,
            "archive_message_count_mismatch",
        )
        with self.zip.open(info) as stream:
            for line in iter(lambda: stream.readline(JSON_LIMIT + 1), b""):
                require(len(line) <= JSON_LIMIT, "message_line_too_large")
                require(line.strip(), "empty_message_record")
                row = parse_json(line)
                self._add_message(row)
                # Stop as soon as the file holds more rows than its manifest declares.
                require(len(self.messages) <= expected, "archive_message_count_mismatch")
        require(len(self.messages) == expected, "archive_message_count_mismatch")

    def _add_message(self, row):
        object_record(row, "invalid_message_record")
        cid, ts = row.get("channel_id"), row.get("ts")
        require(isinstance(cid, str) and cid in self.conversations, "unknown_source_conversation")
        timestamp(ts)
        key = (cid, ts)
        require(key not in self.messages, "duplicate_source_key", channel_id=cid, ts=ts)
        require(isinstance(row.get("text"), str), "invalid_message_text")
        require(isinstance(row.get("user_id"), str), "invalid_message_author")
        self._message_references(row)
        row["_record_sha256"] = hashlib.sha256(line_bytes(row)).hexdigest()
        self.messages[key] = row
        self.by_channel[cid].append(row)

    @staticmethod
    def _message_references(row):
        files = row.get("files", [])
        require(isinstance(files, list), "invalid_message_files")
        for item in files:
            object_record(item, "invalid_message_file")
            require(isinstance(item.get("id"), str) and item["id"], "invalid_message_file")
        parent = row.get("thread_ts")
        require(parent is None or isinstance(parent, str), "invalid_thread_timestamp")
        reactions = row.get("reactions", [])
        require(isinstance(reactions, list), "invalid_message_reactions")
        for item in reactions:
            object_record(item, "invalid_message_reaction")
            actors = item.get("users", [])
            require(isinstance(actors, list) and all(isinstance(actor, str) for actor in actors),
                    "invalid_reaction_actors")
            require(type(item.get("count", 0)) is int and item.get("count", 0) >= 0,
                    "invalid_reaction_count")

    def _record_orphan(self, cid, ts, parent):
        require(
            self.allow_incomplete_threads and self.manifest["format_version"] == 2
            and self.export_state == "complete_with_exceptions",
            "orphan_thread", channel_id=cid, ts=ts, thread_ts=parent,
        )
        require(timestamp(ts)[0] > timestamp(parent)[0], "reply_precedes_root")
        self.thread_diagnostics.append({
            "code": "orphan_thread", "channel_id": cid, "ts": ts, "thread_ts": parent,
        })

    def _threads(self):
        for (cid, ts), row in self.messages.items():
            parent = row.get("thread_ts")
            if not parent or parent == ts:
                row["is_thread_reply"] = False
                continue
            root = self.messages.get((cid, parent))
            if root is None:
                self._record_orphan(cid, ts, parent)
                row["is_thread_reply"] = True
                continue
            require(timestamp(ts)[0] > timestamp(parent)[0], "reply_precedes_root")
            require(
                not root.get("is_thread_reply")
                and root.get("thread_ts") in (None, "", parent),
                "nested_thread",
            )
            row["is_thread_reply"] = True
        for rows in self.by_channel.values():
            rows.sort(key=lambda row: timestamp(row["ts"])[0])

    def verify_assets(self, progress=None):
        available = [item for item in self.files.values() if item.get("available")]
        for index, item in enumerate(available):
            digest, size = hashlib.sha256(), 0
            with self.zip.open(item["path"]) as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
                    size += len(block)
            require(
                size == item["bytes"],
                "attachment_size_mismatch",
                file_id=item["file_id"],
            )
            require(
                digest.hexdigest() == item["sha256"],
                "attachment_digest_mismatch",
                file_id=item["file_id"],
            )
            if progress:
                progress(
                    {
                        "stage": "source-files",
                        "message": "Verifying source attachment bytes",
                        "completed": index + 1,
                        "total": len(available),
                        "status": "running",
                    }
                )
        from .import_emoji import emoji_assets

        self.emoji_assets, self.emoji_aliases = emoji_assets(self)
        return {"attachments": len(available), "custom_emoji": len(self.emoji_assets)}

    def unchanged(self):
        require(digest_file(self.path) == self.sha256, "source_archive_changed")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.zip.close()


def line_bytes(row):
    return json.dumps(
        row, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()


def export_status(manifest):
    if manifest.get("format_version") == 1:
        return "legacy_text_only"
    state = manifest.get("export_state")
    require(state in ("complete", "complete_with_exceptions"), "invalid_export_state")
    return state


def thread_inspection(source):
    diagnostics = source.thread_diagnostics
    roots = {(row["channel_id"], row["thread_ts"]) for row in diagnostics}
    return {
        "orphan_thread_count": len(roots),
        "orphan_reply_count": len(diagnostics),
        "thread_diagnostics": diagnostics[:100],
        "thread_diagnostics_truncated": max(0, len(diagnostics) - 100),
        **({"importable": False} if diagnostics else {}),
    }


def inspect_archive(path):
    with Archive(path, allow_incomplete_threads=True) as source:
        refs = [
            file.get("id")
            for row in source.messages.values()
            for file in row.get("files", [])
        ]
        available = sum(
            bool(source.files.get(fid, {}).get("available")) for fid in set(refs)
        )
        return {
            "path": str(source.path),
            "sha256": source.sha256,
            "source_format": source.manifest["format_version"],
            "workspace": source.workspace,
            "self": source.owner,
            "messages": len(source.messages),
            "replies": sum(
                bool(row.get("is_thread_reply")) for row in source.messages.values()
            ),
            "conversations": len(source.conversations),
            "files": len(refs),
            "attachments": len(set(refs)),
            "downloaded": available,
            "unavailable": len(set(refs)) - available,
            "export_state": source.export_state,
            **thread_inspection(source),
        }
