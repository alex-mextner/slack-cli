"""Private SQLite staging, atomic page checkpoints, and a single-writer lock."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3

from .export_records import USER_MENTION, encode, unavailable_profile
from .slack_identity import SYSTEM_USER

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS jobs(key TEXT PRIMARY KEY,data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS cursors(job TEXT,cursor TEXT,PRIMARY KEY(job,cursor));
CREATE TABLE IF NOT EXISTS conversations(id TEXT PRIMARY KEY,data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS messages(
 channel TEXT,ts TEXT,parent TEXT,is_reply INTEGER,data TEXT NOT NULL,
 fingerprint TEXT NOT NULL,PRIMARY KEY(channel,ts));
CREATE INDEX IF NOT EXISTS messages_threads ON messages(channel,parent);
CREATE TABLE IF NOT EXISTS actors(id TEXT PRIMARY KEY,data TEXT,hint TEXT);
CREATE TABLE IF NOT EXISTS files(id TEXT PRIMARY KEY,data TEXT NOT NULL,result TEXT);
CREATE TABLE IF NOT EXISTS issues(key TEXT PRIMARY KEY,kind TEXT NOT NULL,data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS revisions(
 sequence INTEGER PRIMARY KEY,channel TEXT,ts TEXT,observed_at TEXT,data TEXT NOT NULL);
"""


def private_directory(path):
    if path.is_symlink():
        raise ValueError("export state directory must not be a symbolic link")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.chmod(0o700)


def lock_file(path):
    if path.is_symlink():
        raise ValueError("export lock must not be a symbolic link")
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        if os.name == "nt":
            import msvcrt
            os.write(descriptor, b"0")
            os.lseek(descriptor, 0, os.SEEK_SET)
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(descriptor)
        raise RuntimeError("another export is using this checkpoint") from None
    return descriptor


def fingerprint(record):
    selected = {key: record.get(key) for key in ("user_id", "text", "thread_ts", "files", "reactions")}
    raw = record["slack_raw"]
    selected.update({key: raw.get(key) for key in ("edited", "blocks", "attachments", "subtype")})
    return hashlib.sha256(json.dumps(selected, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class State:
    def __init__(self, path, binding, *, resume=True):
        self.path = Path(path)
        self.connection = None
        self.lock = None
        private_directory(self.path)
        self.lock = lock_file(self.path / "export.lock")
        try:
            self._open(binding, resume)
        except BaseException:
            self.close()
            raise

    def _open(self, binding, resume):
        db_path = self.path / "export.sqlite3"
        if db_path.is_symlink():
            raise ValueError("export database must not be a symbolic link")
        if not resume and db_path.exists():
            raise ValueError("saved export exists; choose a new output or enable resume")
        self.connection = sqlite3.connect(db_path)
        db_path.chmod(0o600)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.executescript(SCHEMA)
        old = self.get_meta("binding")
        if old is not None and old != binding:
            raise ValueError("checkpoint identity/owner, workspace, scope, or output mismatch")
        if old is None:
            self.set_meta("binding", binding)
            self.set_meta("created_at", datetime.now(timezone.utc).isoformat())
            self.set_meta("schema_version", 2)
        if self.get_meta("schema_version") != 2:
            raise ValueError("unsupported export checkpoint version")
        self.connection.commit()

    def close(self):
        if self.connection is not None:
            self.connection.close()
            self.connection = None
        if self.lock is not None:
            os.close(self.lock)
            self.lock = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    @contextmanager
    def transaction(self):
        with self.connection:
            yield

    def get_meta(self, key):
        row = self.connection.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def set_meta(self, key, value):
        self.connection.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, encode(value)))

    def job(self, key):
        row = self.connection.execute("SELECT data FROM jobs WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else {}

    def save_job(self, key, data):
        cursor = data.get("cursor")
        if cursor:
            previous = self.connection.execute(
                "SELECT 1 FROM cursors WHERE job=? AND cursor=?", (key, cursor)).fetchone()
            if previous:
                raise RuntimeError("Slack returned a repeated pagination cursor")
            self.connection.execute("INSERT INTO cursors VALUES(?,?)", (key, cursor))
        self.connection.execute("INSERT OR REPLACE INTO jobs VALUES(?,?)", (key, encode(data)))

    def reset_job(self, key):
        with self.transaction():
            self.connection.execute("DELETE FROM cursors WHERE job=?", (key,))
            self.connection.execute("DELETE FROM jobs WHERE key=?", (key,))

    def queue_job(self, key):
        self.connection.execute("INSERT OR IGNORE INTO jobs VALUES(?,?)", (key, "{}"))

    def pending_threads(self, *, recheck_cached=False):
        condition = "COALESCE(json_extract(data,'$.done'),0)=0"
        if recheck_cached:
            condition += " OR json_extract(data,'$.completed_via')='history_cache'"
        cursor = self.connection.execute(
            "SELECT key FROM jobs WHERE key LIKE 'thread:%' AND (" + condition + ") ORDER BY key")
        yield from (row[0] for row in cursor)

    def conversation(self, row):
        self.connection.execute("INSERT OR REPLACE INTO conversations VALUES(?,?)", (row["id"], encode(row)))

    def conversations(self):
        yield from (json.loads(row[0]) for row in self.connection.execute(
            "SELECT data FROM conversations ORDER BY id"))

    def actor(self, uid, hint=None):
        self.connection.execute("INSERT OR IGNORE INTO actors(id,hint) VALUES(?,?)",
                                (uid, encode(hint or {})))
        if uid == SYSTEM_USER:
            self.set_profile(unavailable_profile(uid, kind="system", name="Slack system event"))

    def set_profile(self, row):
        self.connection.execute("UPDATE actors SET data=? WHERE id=?", (encode(row), row["id"]))

    def needs_profile(self, uid):
        row = self.connection.execute("SELECT data FROM actors WHERE id=?", (uid,)).fetchone()
        return row is not None and row[0] is None

    def unresolved_actors(self):
        yield from self.connection.execute("SELECT id,hint FROM actors WHERE data IS NULL ORDER BY id")

    def add_message(self, record):
        key = (record["channel_id"], record["ts"])
        digest = fingerprint(record)
        old = self.connection.execute(
            "SELECT data,fingerprint FROM messages WHERE channel=? AND ts=?", key).fetchone()
        if old and old["fingerprint"] != digest:
            self.connection.execute(
                "INSERT INTO revisions(channel,ts,observed_at,data) VALUES(?,?,?,?)",
                (*key, datetime.now(timezone.utc).isoformat(), old["data"]))
        self.connection.execute("INSERT OR REPLACE INTO messages VALUES(?,?,?,?,?,?)",
                                (*key, record["thread_ts"], int(record["is_thread_reply"]), encode(record), digest))
        self._references(record)

    def _references(self, record):
        raw = record["slack_raw"]
        self.actor(record["user_id"], raw.get("bot_profile"))
        for uid in USER_MENTION.findall(record["text"]):
            self.actor(uid)
        for reaction in record["reactions"]:
            for uid in reaction["users"]:
                self.actor(uid)
        for item in raw.get("files", []):
            self.connection.execute("INSERT INTO files(id,data) VALUES(?,?) "
                                    "ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                                    (item["id"], encode(item)))
        root = record["thread_ts"] or record["ts"]
        if raw.get("reply_count", 0) or record["is_thread_reply"]:
            self.queue_job("thread:" + record["channel_id"] + ":" + root)

    def get_message(self, channel, ts):
        row = self.connection.execute("SELECT data FROM messages WHERE channel=? AND ts=?",
                                      (channel, ts)).fetchone()
        return json.loads(row[0]) if row else None

    def issue(self, kind, key, **details):
        data = {"kind": kind, "source_key": key, **details}
        self.connection.execute("INSERT OR REPLACE INTO issues VALUES(?,?,?)",
                                (kind + ":" + key, kind, encode(data)))

    def clear_issue(self, kind, key):
        self.connection.execute("DELETE FROM issues WHERE key=?", (kind + ":" + key,))

    def count(self, table, where="", args=()):
        if table not in {"messages", "actors", "files", "issues", "revisions", "conversations"}:
            raise ValueError("unsupported counter")
        return self.connection.execute("SELECT COUNT(*) FROM " + table + where, args).fetchone()[0]

    def json_rows(self, table):
        queries = {
            "messages": "SELECT data FROM messages ORDER BY channel,length(ts),ts",
            "actors": "SELECT data FROM actors ORDER BY id",
            "files": "SELECT result FROM files ORDER BY id",
            "issues": "SELECT data FROM issues ORDER BY key",
            "revisions": "SELECT data FROM revisions ORDER BY sequence",
        }
        for row in self.connection.execute(queries[table]):
            if row[0] is None:
                raise RuntimeError("export has unresolved source records")
            yield json.loads(row[0])
