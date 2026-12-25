"""Small shared migration primitives; exceptions never contain message bodies."""

from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from .migration_messages import describe

# Mattermost's maximum post message length, counted in characters, when the server does not say.
NATIVE_POST_LIMIT = 16383


def post_limit(config):
    """The largest post the destination stores: what its client configuration states, else the usual.

    Mattermost states it as text (MaxPostSize) and it depends on how the server's database was made.
    An answer that is not a positive whole number is not trusted.
    """
    value = config.get("MaxPostSize")
    return int(value) if isinstance(value, str) and value.isdecimal() and int(value) > 0 else NATIVE_POST_LIMIT


class MigrationError(ValueError):
    def __init__(self, code, **details):
        self.code, self.details = code, details
        super().__init__(code + ": " + describe(code, details))


def require(condition, code, **details):
    if not condition:
        raise MigrationError(code, **details)


def reviewed_plan_digest(value):
    """The plan digest printed by a preview: 64 lowercase hexadecimal digits."""
    require(
        isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None,
        "invalid_plan_digest",
    )
    return value


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest_file(path, progress=None):
    """The SHA-256 of a file; `progress`, when given, may cancel the read between blocks."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            if progress:
                progress.check()
            digest.update(block)
    return digest.hexdigest()


def private_directory(path):
    path = Path(path).expanduser()
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    require(not path.is_symlink(), "private_directory_symlink")
    if os.name != "nt":
        path.chmod(0o700)
    return path


def save_json(path, value):
    path = Path(path)
    private_directory(path.parent)
    fd, name = tempfile.mkstemp(prefix="." + path.name, dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(canonical(value) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def timestamp(value):
    require(
        isinstance(value, str) and re.fullmatch(r"[0-9]{10,12}\.[0-9]{1,6}", value),
        "invalid_slack_timestamp",
    )
    seconds, fraction = value.split(".")
    micros = int(seconds) * 1_000_000 + int(fraction.ljust(6, "0"))
    return micros, micros // 1000


def native_emoji_name(name):
    require(isinstance(name, str), "invalid_reaction_name")
    match = re.fullmatch(r"([A-Za-z0-9_+\-]{1,64})(?:::skin-tone-([2-6]))?", name)
    require(match is not None, "invalid_reaction_name")
    base, tone = match.groups()
    if tone:
        base += (
            "_"
            + {
                "2": "light_skin_tone",
                "3": "medium_light_skin_tone",
                "4": "medium_skin_tone",
                "5": "medium_dark_skin_tone",
                "6": "dark_skin_tone",
            }[tone]
        )
    require(len(base) <= 64, "native_reaction_name_too_long")
    return base
