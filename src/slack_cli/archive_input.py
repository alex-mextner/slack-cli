"""Read private Slack archives without extracting untrusted ZIP paths."""

from __future__ import annotations
from collections import defaultdict
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import zipfile
from .migration_common import require, digest_file, timestamp

PREFIX = "slack-archive/"
JSON_LIMIT = 16 * 1024 * 1024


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


def read_json(z, name, default=None):
    full = PREFIX + name
    if full not in z.namelist() and default is not None:
        return default
    info = z.getinfo(full)
    require(info.file_size <= JSON_LIMIT, "archive_metadata_too_large")
    return json.loads(z.read(info))


class Archive:
    def __init__(self, path):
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
        self.manifest = read_json(self.zip, "manifest.json")
        require(
            self.manifest.get("format") == "slack-connector-text-archive",
            "unsupported_archive_format",
        )
        require(
            self.manifest.get("format_version") in (1, 2), "unsupported_archive_version"
        )
        self.workspace = self.manifest["workspace"]["id"]
        self.owner = self.manifest["self"]["id"]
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
        result = {}
        for row in document.get("files", []):
            fid = row.get("file_id")
            require(
                isinstance(fid, str) and fid not in result, "duplicate_attachment_id"
            )
            if row.get("available"):
                path = row.get("path", "")
                require(
                    path.startswith(PREFIX + "files/") and safe_member(path),
                    "unsafe_attachment_path",
                )
                require(
                    path in self.zip.namelist(),
                    "attachment_member_missing",
                    file_id=fid,
                )
                require(
                    type(row.get("bytes")) is int and row["bytes"] >= 0,
                    "invalid_attachment_size",
                )
                require(
                    self.zip.getinfo(path).file_size == row["bytes"],
                    "attachment_size_mismatch",
                    file_id=fid,
                )
                require(
                    re.fullmatch("[a-f0-9]{64}", row.get("sha256", "")) is not None,
                    "invalid_attachment_digest",
                )
            result[fid] = row
        return result

    def _messages(self):
        with self.zip.open(PREFIX + "messages.jsonl") as stream:
            for line in iter(lambda: stream.readline(JSON_LIMIT + 1), b""):
                require(len(line) <= JSON_LIMIT, "message_line_too_large")
                require(line.strip(), "empty_message_record")
                row = json.loads(line)
                self._add_message(row)
        require(
            len(self.messages) == self.manifest.get("message_count"),
            "archive_message_count_mismatch",
        )

    def _add_message(self, row):
        cid, ts = row.get("channel_id"), row.get("ts")
        require(cid in self.conversations, "unknown_source_conversation")
        timestamp(ts)
        key = (cid, ts)
        require(key not in self.messages, "duplicate_source_key", channel_id=cid, ts=ts)
        require(isinstance(row.get("text"), str), "invalid_message_text")
        require(isinstance(row.get("user_id"), str), "invalid_message_author")
        require(isinstance(row.get("files", []), list), "invalid_message_files")
        row["_record_sha256"] = hashlib.sha256(line_bytes(row)).hexdigest()
        self.messages[key] = row
        self.by_channel[cid].append(row)

    def _threads(self):
        for (cid, ts), row in self.messages.items():
            parent = row.get("thread_ts")
            if not parent or parent == ts:
                row["is_thread_reply"] = False
                continue
            root = self.messages.get((cid, parent))
            require(root is not None, "orphan_thread", channel_id=cid, ts=ts)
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


def inspect_archive(path):
    with Archive(path) as source:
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
        }
