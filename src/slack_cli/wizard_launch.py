"""Private, expiring files carry local launch secrets without browser argv exposure."""
from __future__ import annotations

import html
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
import threading
from urllib.parse import unquote, urlsplit
import webbrowser

from .auth_http import AuthError

LAUNCH_LIFETIME = 300


def _loopback_target(url):
    parts = urlsplit(url)
    if (parts.scheme != "http" or not parts.port or parts.netloc != f"localhost:{parts.port}"
            or parts.path != "/" or parts.query
            or not re.fullmatch(r"[a-zA-Z0-9_-]{32,128}", parts.fragment)):
        raise AuthError("The migration launch address must belong to this local application.")
    return html.escape(url, quote=True)


class LaunchFiles:
    """The running server owns cleanup, including files created for later launchers."""
    def __init__(self, *, lifetime=LAUNCH_LIFETIME):
        self.lifetime = lifetime
        self.lock = threading.RLock()
        self.pending = {}
        self.closed = False

    def create(self, url):
        target = _loopback_target(url)
        with self.lock:
            if self.closed:
                raise AuthError("The migration window is closing. Start it again.")
            directory = Path(tempfile.mkdtemp(prefix="slack-cli-launch-"))
            try:
                path = directory / "open.html"
                descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                    stream.write('<!doctype html><meta charset="utf-8">'
                                 '<meta name="referrer" content="no-referrer">'
                                 '<meta http-equiv="refresh" content="0;url=' + target + '">'
                                 '<title>Opening Glide Slack Migration</title>'
                                 '<p>Opening the migration window on this computer. '
                                 '<a href="' + target + '">Continue</a></p>')
                timer = threading.Timer(self.lifetime, self.discard, args=(directory,))
                timer.daemon = True
                self.pending[directory] = timer
                timer.start()
                return path.as_uri()
            except Exception:
                shutil.rmtree(directory, ignore_errors=True)
                raise

    def discard(self, directory):
        with self.lock:
            timer = self.pending.pop(directory, None)
            if timer is not None:
                timer.cancel()
                shutil.rmtree(directory, ignore_errors=True)

    def close(self):
        with self.lock:
            self.closed = True
            for directory in list(self.pending):
                self.discard(directory)


def private_launch_path(uri):
    parts = urlsplit(uri)
    if parts.scheme != "file" or parts.netloc or parts.query or parts.fragment:
        raise AuthError("The migration launcher did not return a private local file.")
    path = Path(unquote(parts.path))
    try:
        file_stat = path.lstat()
        directory_stat = path.parent.lstat()
        private_file = stat.S_ISREG(file_stat.st_mode) and stat.S_IMODE(file_stat.st_mode) == 0o600
        private_directory = stat.S_ISDIR(directory_stat.st_mode) and stat.S_IMODE(directory_stat.st_mode) == 0o700
        owned = file_stat.st_uid == directory_stat.st_uid == os.getuid()
        if not path.is_absolute() or not private_file or not private_directory or not owned:
            raise ValueError("untrusted launch file")
    except (OSError, ValueError) as exc:
        raise AuthError("The private launch file expired. Start slack-cli setup again.") from exc
    return path


def open_window(uri, open_browser=True):
    private_launch_path(uri)
    if not open_browser:
        print("Open this private local file within five minutes on this computer:", file=sys.stderr)
        print(uri, file=sys.stderr)
        return
    if not webbrowser.open(uri, new=0):
        raise AuthError("Could not open a browser. Run slack-cli setup --no-browser to display a private file link.")
