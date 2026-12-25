"""Plan, validate, execute and verify native historical Mattermost imports."""

from __future__ import annotations
import hashlib
import json
from pathlib import Path
from .archive_input import Archive, inspect_archive
from .import_bundle import write_bundle, validate_native_posts
from .import_channels import channel_plans
from .import_identity import resolve_identities, unconfirmed_matches, verify_historical_workspaces
from .import_target import (
    adoption_candidates,
    bind_channels,
    channel_activity,
    channel_ids,
    destination_team,
    keep_recorded_authors,
    reconcile_users,
    require_confirmed_adoption,
    scan_posts,
    selected_messages,
    verify_channel_workspaces,
    verify_source_bindings,
)
from .import_memberships import (
    archived_channels, membership_plan, apply_memberships, private_additions, protected_accounts,
    verify_accounts)
from .import_updates import plan_updates, apply_updates
from .import_verify import verify_import
from .import_emoji_target import prepare_emoji, verify_emoji
from .build_info import runtime_identity
from .migration_common import (
    require,
    private_directory,
    save_json,
    canonical,
    digest_file,
    post_limit,
    MigrationError,
)
from .mm_api import Mattermost
from .operator_command import UNTRANSFERRED, UNTRANSFERRED_NOTE, server_import_command
from .mmctl import Mmctl, ensure_mmctl

# A job in one of these states is still doing, or about to do, its import.
ACTIVE_JOB = ("pending", "in_progress")
IMPORT_JOBS = "/jobs/type/import_process?page=0&per_page=100"


def _notify(progress, stage, message, **extra):
    if progress:
        progress({"stage": stage, "message": message, "status": "running", **extra})


def _operator_plan(archive, server_url, team):
    return {
        "status": "requires_operator",
        "execute": False,
        "requires_operator": True,
        "archive": inspect_archive(archive),
        "server": server_url,
        "team": team,
        "message": "Native historical import requires a Mattermost system administrator or the managed server operator.",
        "server_command": server_import_command(UNTRANSFERRED, team),
        "server_command_note": UNTRANSFERRED_NOTE,
    }


def require_confirmed_identities(plan, confirmed):
    """Nothing is attributed to an active account on the archive's say-so alone."""
    waiting = plan["unconfirmed_identity_matches"]
    require(not waiting or confirmed, "identity_match_unconfirmed", count=len(waiting))


def require_confirmed_private_additions(plan, confirmed):
    """Nobody is added to a private channel that already exists on the archive's say-so alone."""
    waiting = plan["private_channel_additions"]
    people = sum(len(row["usernames"]) for row in waiting)
    require(not waiting or confirmed, "private_channel_additions_unconfirmed", count=people, channels=len(waiting))


def refuse_stopped_import(client, base, team):
    """Mattermost makes every channel before it posts anything, so a job still running has made channels that look
    like an interrupted import's leftovers. The marker and the server's own list tell."""
    _refuse_running_import(client, base / "stopped", {"origin": client.origin, "team": team})


def _plan_digest(plan):
    # The address is how this server was reached, not what the plan changes: the same
    # plan is reviewed through the public service and executed through the maintenance one.
    reviewed = {key: value for key, value in plan.items() if key not in ("server", "adoption_activity")}
    return hashlib.sha256(canonical(reviewed).encode()).hexdigest()


def _missing_files(source):
    return {
        f["id"]
        for row in source.messages.values()
        for f in row.get("files", [])
        if not source.files.get(f["id"], {}).get("available")
    }


class ImportSession:
    def __init__(self, source, client, team, identity_map, progress, operator_id=None, declined=()):
        self.source, self.client, self.team, self.progress = (
            source,
            client,
            team,
            progress,
        )
        self.assets = source.verify_assets(progress)
        self.emoji = prepare_emoji(client, source)
        targets = client.users()
        self.users = resolve_identities(source, targets, identity_map)
        self.unconfirmed = unconfirmed_matches(self.users)
        self.destination = destination_team(client, team)
        self.channels = channel_plans(source, self.users, team)
        bind_channels(client, source, self.users, self.channels, self.destination)
        self.existing = scan_posts(client, source.workspace, self.channels, progress)
        if verify_channel_workspaces(
            client, source, self.users, self.channels, self.destination, self.existing, operator_id,
            declined or (),
        ):
            self.existing = scan_posts(
                client, source.workspace, self.channels, progress
            )
        self.adoption = adoption_candidates(self.channels)
        self.declined = sorted(declined or ())
        verify_historical_workspaces(self.users, self.existing)
        self.author_changes = keep_recorded_authors(
            source, self.users, targets, self.existing
        )
        self.accounts = protected_accounts(targets, self.users)
        verify_source_bindings(source, self.users, self.channels, self.existing)
        self.memberships = membership_plan(
            client, self.channels, self.users, self.destination, targets
        )
        self.membership_changes = len(self.memberships["memberships"])
        self.config = client.request("GET", "/config/client?format=old")
        source.post_limit = post_limit(self.config)
        _, self.truncated = validate_native_posts(source, self.users, self.channels, self.existing)
        self.updates, self.conflicts, self.equivalent = plan_updates(
            source, self.users, self.channels, self.existing
        )
        self.selected = selected_messages(source, self.existing)
        self.selected.update(self.equivalent)

    def largest_attachment(self):
        sizes = [
            item.get("bytes", 0)
            for item in self.source.files.values()
            if item.get("available")
        ]
        return max(sizes, default=0)

    def channel_preview(self):
        fields = (
            "source_id",
            "kind",
            "type",
            "team",
            "name",
            "target_id",
            "legacy_namespace_fallback",
        )
        return [
            {key: channel.get(key) for key in fields}
            for channel in self.channels.values()
        ]

    def preview(self):
        result = {
            "status": "preview",
            "execute": False,
            "server": self.client.origin,
            "team": self.team,
            "target_version": self.config.get("Version"),
            "source_format": self.source.manifest["format_version"],
            "archive_sha256": self.source.sha256,
            "workspace_id": self.source.workspace,
            "messages": len(self.source.messages),
            "existing_messages": len(self.existing),
            "messages_to_import": len(self.selected),
            "conversations": len(self.channels),
            "new_disabled_accounts": [
                {**{k: u[k] for k in ("slack_id", "username", "email", "kind")},
                 "archive_email": u.get("source_email", "")}
                for u in self.users.values()
                if u["new"]
            ],
            "identity_map": {uid: u["username"] for uid, u in self.users.items()},
            "unconfirmed_identity_matches": self.unconfirmed,
            "conflicts": self.conflicts[:100],
            "conflict_count": len(self.conflicts),
            "conflict_digest": hashlib.sha256(
                canonical(self.conflicts).encode()
            ).hexdigest(),
            "source_author_changes": self.author_changes[:100],
            "source_author_change_count": len(self.author_changes),
            "source_author_changes_digest": hashlib.sha256(
                canonical(self.author_changes).encode()
            ).hexdigest(),
            "missing_attachments": len(_missing_files(self.source)),
            "requires_operator": False,
            "export_state": self.source.export_state,
            "source_updates": len(self.updates),
            "representation_equivalent": len(self.equivalent),
            "updates": [
                {
                    key: row[key]
                    for key in ("key", "post_id", "kind", "before_message_sha256")
                }
                for row in self.updates[:100]
            ],
            "updates_digest": hashlib.sha256(
                canonical(self.updates).encode()
            ).hexdigest(),
            "assets": self.assets,
            "emoji": self.emoji,
            "tool": runtime_identity(),
            "membership_changes": self.membership_changes,
            "membership_plan": self.memberships,
            "private_channel_additions": private_additions(self.channels, self.memberships),
            "existing_accounts_digest": hashlib.sha256(canonical(self.accounts).encode()).hexdigest(),
            "largest_attachment_bytes": self.largest_attachment(),
            "channel_plan": self.channel_preview(),
            "private_group_fallbacks": [
                {
                    "channel_id": c["source_id"],
                    "channel_name": c["name"],
                    "members": len(c["members"]),
                }
                for c in self.channels.values()
                if c.get("fallback_from_group_dm")
            ],
        }
        result.update(self.findings())
        result["plan_digest"] = _plan_digest(result)
        return result

    def findings(self):
        """The preview items that exist only when there is something to say, so a plan without them is unchanged."""
        result = {}
        if self.adoption:
            result["adoption_candidates"] = self.adoption
            result["adoption_activity"] = channel_activity(self.client, self.adoption)
        if self.declined:
            result["declined_channels"] = self.declined
        archived = archived_channels(self.channels)
        if archived:
            result["archived_channels"] = archived
        if self.truncated:
            result["truncated_messages"] = {
                "count": len(self.truncated), "post_limit": self.source.post_limit,
                "omitted_characters": sum(row["omitted_characters"] for row in self.truncated),
                "messages": self.truncated[:100]}
        return result

    def prepare_updates(self, receipt):
        for conflict in self.conflicts:
            self.selected.discard((conflict["channel_id"], conflict["ts"]))
        if self.client.native_socket:
            self.selected.update(tuple(row["key"]) for row in self.updates)
            return
        for update in self.updates:
            key = tuple(update["key"])
            self.source.messages[key]["_deferred_update"] = True
            self.selected.discard(key)
        if self.updates:
            receipt["deferred_updates"] = len(self.updates)
            receipt["server_command"] = server_import_command(UNTRANSFERRED, self.team)
            receipt["server_command_note"] = UNTRANSFERRED_NOTE

    def prepared_existing(self):
        result = dict(self.existing)
        if not self.client.native_socket:
            return result
        for update in self.updates:
            before, after = update["before"], update["after"]
            result[(self.source.workspace, *update["key"])] = {
                **before,
                "message": after["message"],
                "props": {**before.get("props", {}), **after["props"]},
            }
        return result

    def needs_native_import(self):
        return bool(
            self.emoji["missing_count"]
            or self.selected
            or any(user["new"] for user in self.users.values())
            or any(not row.get("target_id") for row in self.channels.values())
        )

    def verify(self):
        reconcile_users(self.client, self.users)
        self.destination = destination_team(self.client, self.team)
        bind_channels(
            self.client, self.source, self.users, self.channels, self.destination, settled=True
        )
        memberships = apply_memberships(
            self.client, self.channels, self.users, self.destination, self.memberships
        )
        posts = scan_posts(
            self.client, self.source.workspace, self.channels, self.progress
        )
        result = verify_import(
            self.client, self.source, self.users, self.channels, posts, self.progress
        )
        result.update(verify_emoji(self.client, self.source))
        result["existing_accounts_preserved"] = verify_accounts(self.client, self.accounts)
        result["membership_operations"] = memberships
        self.source.unchanged()
        return result


def _run_directory(base, source, client, me, team, plan_digest):
    binding = {
        "operator_id": me["id"],
        "team": team,
        "workspace_id": source.workspace,
        "archive_sha256": source.sha256,
        "origin": client.origin,
        "plan_digest": plan_digest,
    }
    key = hashlib.sha256(canonical(binding).encode()).hexdigest()[:24]
    return private_directory(base / key), binding


def _existing_bundle(path):
    """The bundle this run directory already built, or None when it has to be built again.

    write_bundle publishes the zip first and the record is written after it, so an interrupt
    or a full disk in between leaves a zip nobody described. That zip cannot be trusted and
    is replaced; a zip that no longer matches a record that exists is another matter: it was
    changed, and the run stops.
    """
    try:
        prior = json.loads(path.with_name("bundle.json").read_text())
        recorded = prior["sha256"]
    except (OSError, ValueError, KeyError, TypeError):
        path.unlink(missing_ok=True)
        return None
    require(recorded == digest_file(path), "native_bundle_changed")
    return prior


def _execute(session, me, run, binding, binary, allow_missing):
    binary = binary or ensure_mmctl(
        session.config.get("Version", ""), progress=session.progress
    )
    client = session.client
    native = Mmctl(
        binary,
        client.origin,
        client.token,
        me["username"],
        client.native_socket,
        run / "reports",
        validation_client=client,
        identities=session.users,
        server_version=session.config.get("Version"),
    )
    path = run / "mattermost-import.zip"
    bundle = _existing_bundle(path) if path.exists() else None
    if bundle is None:
        _notify(
            session.progress, "bundle", "Preparing native posts and binary attachments"
        )
        bundle = write_bundle(
            session.source,
            path,
            session.users,
            team=session.team,
            existing=session.prepared_existing(),
            allow_missing=allow_missing,
            selected=session.selected,
            channels=session.channels,
            create_team=session.destination is None,
        )
        save_json(run / "bundle.json", bundle)
    maximum = int(session.config.get("MaxFileSize", "52428800"))
    require(
        client.native_socket or bundle["bytes"] <= maximum,
        "native_upload_limit",
        archive_bytes=bundle["bytes"],
        server_limit=maximum,
        action="Run the managed server-import command for the private maintenance import limit.",
    )
    before_submit = lambda: (
        apply_updates(client, session.source, session.updates, session.existing, run)
        if session.updates and client.native_socket
        else 0
    )
    job = _native_job(
        client, native, bundle, run, session.progress, binding, before_submit
    )
    result = {"job": {"id": job["id"], "status": job["status"]}, "bundle": bundle}
    if native.validation_receipt is not None:
        result["native_validation"] = native.validation_receipt
    return result


def _native_job(client, native, bundle, run, progress, binding, before_submit):
    checkpoint = run / "job.json"
    prior_job = _checkpoint_job(client, run, bundle)
    if prior_job is not None:
        return _wait_with_receipt(client, prior_job["id"], progress, run, bundle, binding)
    native.validate(bundle["path"])
    name = (
        bundle["path"]
        if client.native_socket
        else client.upload(
            bundle["path"], run / "upload.json", progress, binding=binding
        )
    )
    jobs = client.request("GET", "/jobs/type/import_process?page=0&per_page=100")
    prior = [
        job
        for job in jobs
        if job.get("data", {}).get("import_file") == name
        and job["status"] in ("pending", "in_progress", "success")
    ]
    require(len(prior) <= 1, "multiple_native_import_jobs")
    if prior:
        job = prior[0]
    else:
        before_submit()
        job = _submit_native(client, native, name, run, bundle)
    save_json(checkpoint, {"id": job["id"], "bundle_sha256": bundle["sha256"]})
    return _wait_with_receipt(client, job["id"], progress, run, bundle, binding)


def _wait_with_receipt(client, job_id, progress, run, bundle, binding):
    try:
        return wait_owned_job(client, job_id, progress)
    except MigrationError as error:
        if _still_running(error):
            pending = run / "pending.json"
            state = {"status": "native_import_pending", "job_id": job_id,
                     "bundle_sha256": bundle["sha256"], "left_running": True}
            save_json(pending, state)
            save_json(_pending_marker(run, binding), {**state, "receipt": str(pending)})
            error.details["receipt"] = str(pending)
        raise


def _pending_marker(run, binding):
    """Where a job left running is recorded: one marker per destination, server and team.

    Whoever starts an import on that destination, from whatever archive, with whatever plan,
    meets the same marker; neither the archive, nor the operator, nor the plan digest (which
    moves with every message the job commits) is part of the key.
    """
    destination = {"origin": binding["origin"], "team": binding["team"]}
    key = hashlib.sha256(canonical(destination).encode()).hexdigest()[:24]
    return run.parent / ("pending-" + key + ".json")


def _find_job(client, job_id):
    try:
        return client.request("GET", "/jobs/" + job_id)
    except MigrationError as error:
        if error.details.get("status") == 404:
            return None
        raise


def _running_jobs(client, run, binding):
    """The native jobs still importing on this destination: the one a wait left behind, and the server's own."""
    running = {}
    marker = _pending_marker(run, binding)
    if marker.exists():
        state = json.loads(marker.read_text())
        job = _find_job(client, state["job_id"])
        status = job.get("status") if job else None
        if status in ACTIVE_JOB:
            running[state["job_id"]] = {"status": status, "receipt": str(marker)}
        else:
            suffix = hashlib.sha256(state["job_id"].encode()).hexdigest()[:12]
            marker.replace(marker.with_name("resolved-" + suffix + ".json"))
    # The isolated maintenance server is new, so a job its database remembers as in progress
    # belongs to a server that no longer exists; only the public service can have a live one.
    if not client.native_socket:
        for job in client.request("GET", IMPORT_JOBS):
            if job.get("status") == "in_progress":
                running.setdefault(job["id"], {"status": "in_progress"})
    return running


def refuse_live_import_job(client):
    """Refuse while the live service runs or has queued an import job, whoever started it.

    The operator route stops ChatApp, which kills such a job half way. The check inside the
    isolated maintenance server cannot see it (that server is new, so it skips the job list),
    and the preview cannot either, so the operator asks the public service itself first.
    """
    for job in client.request("GET", IMPORT_JOBS):
        if job.get("status") in ACTIVE_JOB:
            raise MigrationError("native_import_in_progress", job_id=job["id"], status=job["status"])


def _refuse_running_import(client, run, binding):
    """No native import starts while another is running on this destination, whoever started it.

    A second job would import again every message the first has not committed yet. The one
    exception is the job this very run directory submitted: it is waited for, not duplicated.
    """
    checkpoint = run / "job.json"
    resumed = json.loads(checkpoint.read_text())["id"] if checkpoint.exists() else None
    others = {job_id: row for job_id, row in _running_jobs(client, run, binding).items() if job_id != resumed}
    if others:
        job_id = sorted(others)[0]
        raise MigrationError("native_import_in_progress", job_id=job_id, **others[job_id])


def _checkpoint_job(client, run, bundle):
    checkpoint = run / "job.json"
    if not checkpoint.exists():
        return None
    state = json.loads(checkpoint.read_text())
    require(state["bundle_sha256"] == bundle["sha256"], "job_checkpoint_mismatch")
    job = client.request("GET", "/jobs/" + state["id"])
    if job.get("status") not in ("error", "canceled", "warning"):
        return job
    suffix = hashlib.sha256(state["id"].encode()).hexdigest()[:12]
    save_json(
        run / ("failed-job-" + suffix + ".json"), {"checkpoint": state, "job": job}
    )
    checkpoint.unlink()
    upload = run / "upload.json"
    if upload.exists():
        upload.rename(run / ("failed-upload-" + suffix + ".json"))
    return None


def _submit_native(client, native, name, run, bundle):
    save_json(
        run / "submission.json",
        {"import_file": name, "bundle_sha256": bundle["sha256"]},
    )
    try:
        return native.process(name, local=bool(client.native_socket))
    except BaseException as original:
        jobs = client.request("GET", "/jobs/type/import_process?page=0&per_page=100")
        matches = [
            job
            for job in jobs
            if job.get("data", {}).get("import_file") == name
            and job["status"] in ("pending", "in_progress", "success")
        ]
        require(len(matches) <= 1, "native_import_submission_ambiguous")
        if matches:
            job = matches[0]
            save_json(
                run / "job.json", {"id": job["id"], "bundle_sha256": bundle["sha256"]}
            )
            client.cancel_job(job["id"])
        raise original


def _still_running(error):
    """Only the wait ran out: the job itself is healthy and keeps running on the server."""
    return isinstance(error, MigrationError) and error.code == "native_import_pending"


def _cancel_owned(client, job_id, original):
    try:
        client.cancel_job(job_id)
    except BaseException as cancellation:
        raise MigrationError(
            "native_import_cancel_failed",
            job_id=job_id,
            error=type(cancellation).__name__,
        ) from original


def _finished_badly(error):
    """The server itself says the job ended without succeeding: nothing is left to cancel."""
    return isinstance(error, MigrationError) and error.code == "native_import_failed"


def _left_running(job_id, original):
    """A wait that ended without a verdict: the job may well be running, and is left alone."""
    if _still_running(original):
        return original
    error = MigrationError("native_import_pending", job_id=job_id, reason=type(original).__name__)
    error.__cause__ = original
    return error


def wait_owned_job(client, job_id, progress=None):
    """Wait for a native job. It is cancelled only when the person running it stops it.

    A wait that ran out, or lost its connection for good, says nothing about the job, which
    is healthy as far as anyone knows: the public service keeps it and a later run finds it
    again. The isolated maintenance server is the exception: it is torn down as soon as this
    returns and would take a job that is still running with it, so there the job is
    cancelled and acknowledged first, whatever ended the wait.
    """
    try:
        return client.wait_job(job_id, progress)
    except BaseException as original:
        if _finished_badly(original):
            raise
        maintenance = bool(getattr(client, "native_socket", None))
        if not maintenance and isinstance(original, Exception):
            raise _left_running(job_id, original)
        _cancel_owned(client, job_id, original)
        if _still_running(original):
            raise MigrationError(
                "native_import_timed_out", job_id=job_id, status="canceled"
            ) from original
        raise


def _finish(session, receipt, result, run):
    verification = session.verify()
    incomplete = bool(
        receipt["missing_attachments"]
        or receipt["conflicts"]
        or receipt.get("deferred_updates")
        or receipt.get("truncated_messages")
        or session.source.export_state != "complete"
    )
    receipt.update(
        status="complete_with_exceptions" if incomplete else "complete",
        execute=True,
        verified_messages=verification["messages"],
        verification=verification,
        receipt=str(run / "receipt.json"),
        **result,
    )
    save_json(run / "receipt.json", receipt)
    if session.progress:
        session.progress(
            {
                "stage": "complete",
                "message": "Mattermost import verification finished",
                "status": "done",
            }
        )
    return receipt


def import_archive(
    archive,
    server_url,
    access_token=None,
    team="glide-vc",
    progress=None,
    state_dir=None,
    identity_map=None,
    execute=False,
    local_socket=None,
    mmctl_binary=None,
    allow_missing_attachments=False,
    expected_plan_digest=None,
    confirm_identity_matches=False,
    confirm_private_additions=False,
    confirm_channel_adoption=None,
    declined_channels=None,
):
    # What changes Mattermost is always a plan a person reviewed, never a default.
    require(not execute or expected_plan_digest is not None, "import_plan_digest_required")
    confirmed_channels, declined = channel_ids(confirm_channel_adoption), channel_ids(declined_channels)
    require(declined != "all", "invalid_channel_id")
    client = Mattermost(server_url, access_token, native_socket=local_socket)
    _notify(progress, "preflight", "Checking Mattermost permissions")
    me = client.me()
    if "system_admin" not in me.get("roles", "").split():
        result = _operator_plan(archive, server_url, team)
        require(
            not execute,
            "mattermost_system_admin_required",
            server_command=result["server_command"],
        )
        return result
    base = private_directory(
        state_dir or Path.home() / ".local/state/glide-slack-cli/imports"
    )
    with Archive(archive) as source:
        session = ImportSession(source, client, team, identity_map, progress, operator_id=me["id"], declined=declined)
        if session.adoption:
            refuse_stopped_import(client, base, team)
        receipt = session.preview()
        run, binding = _run_directory(
            base, source, client, me, team, receipt["plan_digest"]
        )
        save_json(run / "plan.json", receipt)
        if not execute:
            return receipt
        # Before the plan is compared: a job that is still committing messages keeps changing it,
        # and "the plan changed" would hide the real reason to wait.
        _refuse_running_import(client, run, binding)
        require(expected_plan_digest == receipt["plan_digest"], "import_plan_changed")
        require(
            not receipt["missing_attachments"] or allow_missing_attachments,
            "attachment_unavailable",
            count=receipt["missing_attachments"],
        )
        require_confirmed_identities(receipt, confirm_identity_matches)
        require_confirmed_private_additions(receipt, confirm_private_additions)
        require_confirmed_adoption(session.adoption, confirmed_channels)
        session.prepare_updates(receipt)
        result = (
            _execute(session, me, run, binding, mmctl_binary, allow_missing_attachments)
            if session.needs_native_import()
            else {"job": None, "bundle": None}
        )
        return _finish(session, receipt, result, run)
