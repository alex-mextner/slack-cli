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
from .wizard_instance import existing_instance, request_launch, remove_instance, save_instance
from .wizard_launch import open_window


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
        open_window(request_launch(running), open_browser)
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
        open_window(app.launch_files.create(app.origin + "/#" + app.secret), open_browser)
        print("Migration window is running on this computer. Press Ctrl+C to close it.", file=sys.stderr)
        server.serve_forever()
    except KeyboardInterrupt:
        _finish_active_job(app)
    finally:
        remove_instance(app)
        server.server_close()
        app.launch_files.close()
    return 0
