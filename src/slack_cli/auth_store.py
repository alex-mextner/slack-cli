"""Private, atomic credential storage with cross-process refresh coordination."""
from __future__ import annotations

from contextlib import contextmanager
import copy
import json
import os
from pathlib import Path
import tempfile
import threading

from .auth_config import config_root
from .auth_http import AuthError

try:
    import fcntl
except ImportError:  # Windows installers use a per-user profile directory.
    fcntl = None

PUBLIC_FIELDS = ("provider", "origin", "workspace_id", "workspace_name", "user_id",
                 "username", "email", "is_admin", "expires_at", "scopes", "connected_at")


class ProfileStore:
    def __init__(self, root=None):
        self.root = Path(root) if root is not None else config_root()
        self.path = self.root / "profiles.json"
        self._mutex = threading.RLock()
        self._depth = 0

    def _prepare(self):
        if self.root.is_symlink():
            raise AuthError("The credential directory must not be a symbolic link.")
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.root.chmod(0o700)
        if self.path.is_symlink():
            raise AuthError("The credential file must not be a symbolic link.")

    @contextmanager
    def locked(self):
        with self._mutex:
            if self._depth:
                yield self
                return
            self._prepare()
            flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(self.root / "profiles.lock", flags, 0o600)
            try:
                os.fchmod(fd, 0o600)
                if fcntl:
                    fcntl.flock(fd, fcntl.LOCK_EX)
                self._depth += 1
                yield self
            finally:
                self._depth = 0
                os.close(fd)

    def _load(self):
        if not self.path.exists():
            return {"version": 1, "profiles": {}, "active": {}}
        if self.path.stat().st_size > 1024 * 1024:
            raise AuthError("The saved account file is too large.")
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError) as exc:
            raise AuthError("Could not read saved accounts. Reconnect through the migration window.") from exc
        if not isinstance(data, dict) or not isinstance(data.get("profiles"), dict):
            raise AuthError("Saved account data is invalid. Reconnect your account.")
        self.path.chmod(0o600)
        return data

    def _write(self, data):
        fd, temporary = tempfile.mkstemp(prefix=".profiles-", dir=self.root)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                os.fchmod(stream.fileno(), 0o600)
                json.dump(data, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def read(self, provider, *, origin=None, workspace=None):
        with self.locked():
            data = self._load()
            active = data.get("active", {}).get(provider)
            entries = list(data["profiles"].items())
            entries.sort(key=lambda item: item[0] != active)
            for _, profile in entries:
                if _matches(profile, provider, origin, workspace):
                    return copy.deepcopy(profile)
        return None

    def save(self, provider, credential):
        if credential.get("provider") != provider or not credential.get("access_token"):
            raise AuthError("Cannot save an incomplete sign-in.")
        with self.locked():
            data = self._load()
            key = _profile_key(credential)
            data["profiles"][key] = copy.deepcopy(credential)
            data.setdefault("active", {})[provider] = key
            self._write(data)

    def clear(self, provider, *, origin=None, workspace=None):
        with self.locked():
            data = self._load()
            remove = [key for key, profile in data["profiles"].items()
                      if _matches(profile, provider, origin, workspace)]
            for key in remove:
                del data["profiles"][key]
            if data.get("active", {}).get(provider) in remove:
                data["active"].pop(provider, None)
            if remove:
                self._write(data)
            return len(remove)

    def public_status(self):
        with self.locked():
            return [{key: copy.deepcopy(value) for key, value in profile.items() if key in PUBLIC_FIELDS}
                    for profile in self._load()["profiles"].values()]


def _matches(profile, provider, origin, workspace):
    return (profile.get("provider") == provider
            and (origin is None or profile.get("origin") == origin)
            and (workspace is None or profile.get("workspace_id") == workspace))


def _profile_key(profile):
    return "|".join(str(profile.get(key, "")) for key in ("provider", "origin", "workspace_id"))
