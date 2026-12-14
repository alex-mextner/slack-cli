"""Launch or safely reopen the friendly local migration window."""
from __future__ import annotations

import html
from pathlib import Path
import sys
import tempfile
import webbrowser

from .auth_http import AuthError
from .auth_loopback import bind_server
from .auth_store import ProfileStore
from .wizard_http import WizardApplication, handler_for
from .wizard_instance import existing_instance, instance_url, remove_instance, save_instance


def _open_window(url, open_browser):
    if not open_browser:
        print("Open this private local link in a browser on this computer:", file=sys.stderr)
        print(url, file=sys.stderr)
        return
    if not webbrowser.open(url, new=0):
        raise AuthError("Could not open a browser. Run slack-cli setup --no-browser to display the local link.")


def _visible_failure(message):
    with tempfile.NamedTemporaryFile(prefix="slack-cli-window-", suffix=".html", mode="w", delete=False) as stream:
        stream.write("<!doctype html><meta charset=utf-8><title>Glide Slack Migration</title>"
                     "<h1>Migration window needs attention</h1><p>" + html.escape(message) + "</p>")
        path = Path(stream.name)
    webbrowser.open(path.as_uri(), new=0)


def _finish_active_job(app):
    if app.jobs.job.get("cancellable"):
        app.jobs.cancelled.set()
    worker = app.jobs.worker
    if worker and worker.is_alive():
        print("Finishing the current safe checkpoint. Server imports must finish before exit.", file=sys.stderr)
        while worker.is_alive():
            worker.join(timeout=1)


def serve(*, open_browser=True, archive=None, store=None):
    store = store or ProfileStore()
    running = existing_instance(store)
    if running:
        _open_window(instance_url(running), open_browser)
        print("Reopened the existing migration window.", file=sys.stderr)
        return 0
    from .auth_discovery import discover
    discover(root=store.root)
    app = WizardApplication(store, initial_archive=archive)
    try:
        server = bind_server(handler_for(app))
    except AuthError as exc:
        if open_browser:
            _visible_failure(str(exc))
        raise
    try:
        save_instance(app)
        _open_window(app.origin + "/#" + app.secret, open_browser)
        print("Migration window is running on this computer. Press Ctrl+C to close it.", file=sys.stderr)
        server.serve_forever()
    except KeyboardInterrupt:
        _finish_active_job(app)
    finally:
        remove_instance(app)
        server.server_close()
    return 0
