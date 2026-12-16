"""Resumable, self-contained export of an explicitly authorized Slack user."""
from __future__ import annotations

from getpass import getpass
import os
from pathlib import Path
import re
import sys
import time
from urllib.parse import urlsplit

from .export_api import (SCOPES, METHODS, ExportCancelled, NoRedirect, Progress,
                         Slack, checked_response, retry_delay)
from .export_bundle import publish
from .export_files import collect_files, collect_emoji_assets
from .export_history import (collect_emoji, collect_histories, collect_profiles,
                             collect_reactions, collect_threads, inventory)
from .export_records import encode, normalize
from .export_state import State
from .export_selection import canonical_channels, selected_inventory


def manifest():
    from .auth_config import slack_manifest
    return slack_manifest()


def origin_for(auth):
    origin = str(auth.get("url", "")).rstrip("/")
    parsed = urlsplit(origin)
    if (parsed.scheme != "https" or not parsed.hostname
            or not parsed.hostname.endswith(".slack.com")
            or parsed.username or parsed.password or parsed.port not in (None, 443)
            or parsed.path or parsed.query or parsed.fragment):
        raise ValueError("unexpected workspace origin")
    return origin


def authorized_session(workspace, token=None, *, progress=None):
    if token is None:
        token = os.environ.get("SLACK_USER_TOKEN")
    if token is None:
        if not sys.stdin.isatty():
            raise ValueError("Slack authorization is not configured; run slack-cli login slack")
        token = getpass("Authorized Slack user OAuth token: ")
    api = Slack(token, progress=progress)
    auth = api.call("auth.test")
    if auth.get("team_id") != workspace or not auth.get("user_id"):
        raise ValueError("workspace or authorized user identity mismatch")
    return api, auth["user_id"], origin_for(auth)


def creation_cutoff():
    whole, remainder = divmod(time.time_ns(), 1_000_000_000)
    return f"{whole}.{remainder // 1000:06d}"


def collect(api, state, binding, progress, allow_partial):
    cutoff = state.get_meta("cutoff")
    if cutoff is None:
        cutoff = creation_cutoff()
        with state.transaction():
            state.set_meta("cutoff", cutoff)
            state.actor(binding["owner"])
    progress.emit("inventory", resumed=bool(state.job("inventory")))
    if "channels" in binding:
        selected_inventory(api, state, binding["scope"], binding["channels"], progress)
    else:
        inventory(api, state, binding["scope"], progress)
    collect_histories(api, state, binding["owner"], binding["origin"], cutoff, progress)
    collect_threads(api, state, binding["owner"], binding["origin"], cutoff, progress, allow_partial)
    collect_reactions(api, state, progress)
    collect_profiles(api, state, progress)
    collect_files(api, state, progress)
    collect_emoji(api, state, progress)
    collect_emoji_assets(state, progress)
    return cutoff


def export(workspace, scope, output, *, token=None, progress=None, cancel=None,
           resume=True, state_dir=None, allow_partial=False, channels=None):
    """Export into a create-only ZIP; cancellation/failures retain private staging.

    token may be an OAuth user token or a zero-argument provider that refreshes it.
    progress receives dictionaries; cancel may be threading.Event or a callable.
    A checkpoint is bound to workspace, owner, scope, origin, output and explicit channels.
    """
    channels = canonical_channels(channels)
    output = Path(output).expanduser().absolute()
    if output.exists() or output.is_symlink():
        raise ValueError("output already exists; choose a new output for a fresh export")
    if not re.fullmatch(r"T[A-Z0-9]+", workspace):
        raise ValueError("expected Slack workspace ID")
    if scope not in {"all", "dm"}:
        raise ValueError("export scope must be all or dm")
    output.parent.mkdir(parents=True, exist_ok=True)
    notifier = Progress(progress, cancel)
    api, owner, origin = authorized_session(workspace, token, progress=notifier)
    binding = {"workspace": workspace, "owner": owner, "origin": origin,
               "scope": scope, "output": str(output.resolve())}
    if channels is not None:
        binding["channels"] = channels
    staging = Path(state_dir).expanduser() if state_dir else output.with_name(output.name + ".work")
    with State(staging, binding, resume=resume) as state:
        cutoff = collect(api, state, binding, notifier, allow_partial)
        return publish(state, binding, cutoff, output, notifier)
