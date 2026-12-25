"""ChatApp operator maintenance: stopped-service backup, private import, restore."""

from __future__ import annotations
import contextlib
from contextlib import contextmanager
import copy
import json
import os
from pathlib import Path
import pwd
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from .importer import (
    import_archive, refuse_live_import_job, require_confirmed_identities, require_confirmed_private_additions)
from .import_target import channel_ids, require_confirmed_adoption
from .migration_common import require, private_directory, reviewed_plan_digest, save_json, MigrationError
from .mmctl_compat import binary_identity
from .mm_api import Mattermost
from .mmctl import ensure_mmctl
from .operator_auth import declared_owner, declared_origin, owner_session, borrowed_session
from .operator_interrupts import INTERRUPTS, routed
from .operator_isolation import isolated
from .operator_staging import PREVIEW, service_lock, staged_archive

SERVICE = "chatapp.service"
TIMER = "chatapp-backup.timer"
SOCKET = Path("/run/chatapp/local.socket")
STATE = Path("/persist/var/lib/chatapp")
CONFIG = STATE / "config/config.json"
LIMIT = 512 * 1024 * 1024
RESTORE_ATTEMPTS = 3
RESTORE_PAUSE = 5


def _systemctl(*arguments, check=True):
    binary = shutil.which("systemctl") or "/run/current-system/sw/bin/systemctl"
    return subprocess.run(
        [binary, *arguments],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=360,
        check=check,
        # Its own session: a Ctrl+C at the terminal must not reach a service action that
        # is stopping or restoring ChatApp.
        start_new_session=True,
    )


def _active(name):
    return _systemctl("is-active", "--quiet", name, check=False).returncode == 0


def _notify(progress, stage, message):
    if progress:
        progress({"stage": stage, "message": message, "status": "running"})


def _runtime():
    require(_active(SERVICE), "chatapp_service_not_active")
    pid = int(
        _systemctl("show", SERVICE, "--property=MainPID", "--value").stdout.strip()
    )
    require(pid > 0, "chatapp_service_pid_missing")
    executable = Path("/proc") / str(pid) / "exe"
    executable = executable.resolve(strict=True)
    require(executable.name == "mattermost", "chatapp_unexpected_runtime")
    upstream = executable.parent.parent
    require((upstream / "bin/mmctl").is_file(), "chatapp_mmctl_missing")
    return upstream


def _backup_after(stopped_at):
    latest = STATE / "backups/latest.json"
    require(
        latest.exists() and latest.stat().st_mtime >= stopped_at,
        "chatapp_backup_not_completed",
    )
    value = json.loads(latest.read_text())
    archive = STATE / "backups" / value.get("archive", "")
    require(
        archive.is_file() and archive.stat().st_size > 0,
        "chatapp_backup_archive_missing",
    )
    zfs = shutil.which("zfs") or "/run/current-system/sw/bin/zfs"
    result = subprocess.run(
        [zfs, "list", "-H", "-t", "snapshot", "-o", "name", value["snapshot"]],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    require(
        result.stdout.strip() == value["snapshot"], "chatapp_backup_snapshot_missing"
    )
    return {key: value[key] for key in ("name", "archive", "snapshot")}


def _restore_service():
    """Start ChatApp again and prove it runs; a failed start is retried, never skipped."""
    for attempt in range(RESTORE_ATTEMPTS):
        with contextlib.suppress(subprocess.SubprocessError, OSError):
            _systemctl("start", SERVICE)
        if _active(SERVICE):
            return
        if attempt + 1 < RESTORE_ATTEMPTS:
            time.sleep(RESTORE_PAUSE)
    raise MigrationError("chatapp_service_restore_failed")


@contextmanager
def _maintenance(progress, before_stop=None):
    """Stop ChatApp for the import and start it again; `before_stop` may refuse, while nothing is stopped yet."""
    timer_active, service_stopped = _active(TIMER), False
    try:
        if timer_active:
            _systemctl("stop", TIMER)
        _notify(
            progress,
            "maintenance",
            "Stopping ChatApp and creating its consistent backup",
        )
        if before_stop is not None:
            before_stop()
        stopped_at = time.time()
        service_stopped = True
        with INTERRUPTS.waiting():
            _systemctl("stop", SERVICE)
        require(not _active(SERVICE), "chatapp_service_still_active")
        yield _backup_after(stopped_at)
    finally:
        try:
            if service_stopped:
                try:
                    _notify(progress, "restore", "Starting the managed ChatApp service")
                finally:
                    _restore_service()
        finally:
            if timer_active:
                _systemctl("start", TIMER)


@contextmanager
def _as_user(account):
    """Make what is created inside belong to the service account.

    Not a security boundary: only the effective IDs change, so root can be taken back.
    Nothing parsed from the archive, and nothing downloaded, runs inside it; that is
    operator_isolation.isolated, which gives up root for good.
    """
    require(threading.active_count() == 1, "server_import_requires_dedicated_process")
    groups, uid, gid = os.getgroups(), os.geteuid(), os.getegid()
    try:
        os.setgroups([])
        os.setegid(account.pw_gid)
        os.seteuid(account.pw_uid)
        yield
    finally:
        os.seteuid(uid)
        os.setegid(gid)
        os.setgroups(groups)


def _local_config(source, workspace):
    value = copy.deepcopy(source)
    require(
        not value.get("ClusterSettings", {}).get("Enable"),
        "chatapp_cluster_import_unsupported",
    )
    value["ServiceSettings"].update(
        SiteURL="http://127.0.0.1:18074",
        ListenAddress="127.0.0.1:18074",
        EnableLocalMode=True,
        LocalModeSocketLocation=str(workspace / "local.socket"),
    )
    value["FileSettings"]["MaxFileSize"] = LIMIT
    value.setdefault("TeamSettings", {})["EnableJoinLeaveMessageByDefault"] = False
    value.setdefault("EmailSettings", {}).update(
        SendEmailNotifications=False, SendPushNotifications=False
    )
    # The server edits historical posts (apply_updates) and imports against the production database
    # and files. A plugin that relays or reacts to post events would send those rewritten posts on
    # to outside systems, and Mattermost enables plugins unless told otherwise.
    value.setdefault("PluginSettings", {}).update(
        Enable=False, AutomaticPrepackagedPlugins=False
    )
    value.setdefault("LogSettings", {}).update(
        EnableFile=False,
        EnableConsole=True,
        ConsoleLevel="WARN",
        EnableDiagnostics=False,
    )
    return value


def _stop_server(process):
    """End the isolated server for certain: ask, wait, then insist.

    Nothing in here may skip the kill, whatever the wait or the request to stop raises.
    """
    with contextlib.suppress(Exception):
        process.terminate()
    try:
        process.wait(timeout=60)
    except Exception:
        with contextlib.suppress(Exception):
            process.kill()
        with contextlib.suppress(Exception):
            process.wait(timeout=10)


@contextmanager
def _server(upstream, source_config, workspace, account):
    config = workspace / "config.json"
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("MM_", "MMCTL_"))
    }
    environment.update(GOMAXPROCS="2", GOMEMLIMIT="768MiB")
    process = None
    try:
        with _as_user(account):
            save_json(config, _local_config(source_config, workspace))
            descriptor = os.open(workspace / "server.log", os.O_WRONLY | os.O_CREAT
                                 | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "wb") as log:
            process = subprocess.Popen(
                [str(upstream / "bin/mattermost"), "server", "--config", str(config)],
                cwd=upstream,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                user=account.pw_uid,
                group=account.pw_gid,
                extra_groups=[],
                # Its own session: a Ctrl+C at the terminal reaches only this command,
                # which decides when the server may go.
                start_new_session=True,
            )
            client = Mattermost(
                "http://127.0.0.1:18074", local_socket=workspace / "local.socket"
            )
            _wait_ready(client, process)
            yield workspace / "local.socket"
    finally:
        if process:
            _stop_server(process)
        with _as_user(account), contextlib.suppress(OSError):
            config.unlink(missing_ok=True)


def _wait_ready(client, process):
    deadline = time.monotonic() + 120
    with INTERRUPTS.waiting():
        while time.monotonic() < deadline:
            require(process.poll() is None, "maintenance_server_exited")
            try:
                if client.request("GET", "/system/ping").get("status") == "OK":
                    return
            except (OSError, ValueError):
                pass
            time.sleep(0.25)
    raise RuntimeError("maintenance_server_readiness_deadline")


def _operator_session(credential=None, report=None):
    environment = _systemctl(
        "show", SERVICE, "--property=Environment", "--value"
    ).stdout
    port, email, password_file = declared_owner(environment)
    if credential is not None:
        return borrowed_session(port, email, declared_origin(environment), credential)
    return owner_session(port, email, password_file, report)


def _preflight(
    archive,
    team,
    upstream,
    client,
    progress,
    identity_map,
    state_dir,
    execute,
    allow_missing,
    declined_channels=None,
):
    preview = import_archive(
        archive,
        client.origin,
        client.token,
        team=team,
        local_socket=SOCKET,
        mmctl_binary=upstream / "bin/mmctl",
        execute=False,
        progress=progress,
        identity_map=identity_map,
        state_dir=state_dir,
        declined_channels=declined_channels,
    )
    require(
        preview.get("largest_attachment_bytes", 0) <= LIMIT,
        "native_file_size_limit",
        server_limit=LIMIT,
    )
    if execute:
        require(
            not preview["conflicts"],
            "destination_conflicts_require_review",
            count=len(preview["conflicts"]),
        )
        require(
            not preview["missing_attachments"] or allow_missing,
            "attachment_unavailable",
            count=preview["missing_attachments"],
        )
    return preview


def _execute_server(
    archive, team, upstream, client, progress, identity_map, state_dir, allow_missing, target_version,
    *, plan_digest=None, confirm_identity_matches=False, confirm_private_additions=False,
    confirm_channel_adoption=None, declined_channels=None,
    before_stop=None,
):
    source = Path(archive)
    require(
        shutil.disk_usage(STATE).free > source.stat().st_size * 3 + 1024 * 1024 * 1024,
        "server_import_disk_headroom",
    )
    account = pwd.getpwnam("chatapp")
    base = Path(state_dir) if state_dir else STATE / "migration-runs"
    return _run(source, team, progress, identity_map, upstream, base, account,
                allow_missing, access_token=client.token, target_version=target_version,
                plan_digest=plan_digest, confirm_identity_matches=confirm_identity_matches,
                confirm_private_additions=confirm_private_additions,
                confirm_channel_adoption=confirm_channel_adoption, declined_channels=declined_channels,
                before_stop=before_stop)


def _identity_mapping(value):
    if isinstance(value, (str, Path)):
        path = Path(value)
        require(path.stat().st_size <= 1024 * 1024, "identity_map_too_large")
        value = json.loads(path.read_text())
    require(value is None or isinstance(value, (dict, list)), "invalid_identity_map")
    return copy.deepcopy(value)


def _staged_import(staged, team, execute, progress, identity_map, state_dir,
                   allow_missing, operator_credential, account, *,
                   expected_plan_digest=None, confirm_identity_matches=False,
                   confirm_private_additions=False,
                   confirm_channel_adoption=None, declined_channels=None):
    upstream = _runtime()
    session = _operator_session(operator_credential, progress)
    with session as client:
        # The staged archive is untrusted. Parsing it (ZIP, JSON, image decoders) is the
        # exposed surface, so the preview runs in a worker that has given up root for good,
        # exactly like the real import; root keeps only staging, the lock, the service
        # actions and what it reads back from the worker as plain JSON.
        preview = isolated(account, lambda report: _preflight(
            staged.path, team, upstream, client, report, identity_map,
            staged.directory / PREVIEW, execute, allow_missing, declined_channels), progress)
        if preview.get("adoption_candidates"):
            # The channels an import job still running has made so far look like an interrupted import's leftovers.
            refuse_live_import_job(client)
        require(preview["archive_sha256"] == staged.sha256, "operator_archive_changed")
        if not execute:
            return preview
        # Execution is bound to the plan the operator reviewed, and the import inside the
        # maintenance window must still produce that same plan.
        require(preview["plan_digest"] == expected_plan_digest, "import_plan_changed")
        require_confirmed_identities(preview, confirm_identity_matches)
        require_confirmed_private_additions(preview, confirm_private_additions)
        require_confirmed_adoption(preview.get("adoption_candidates", []), channel_ids(confirm_channel_adoption))
        # Stopping ChatApp ends whatever import job the live service is running; refuse while one is,
        # now to fail early and again immediately before the stop, since preparing the native client
        # can take minutes and another administrator's import does not take the service lock.
        refuse_live_import_job(client)
        return _execute_server(staged.path, team, upstream, client, progress, identity_map,
                               state_dir, allow_missing, preview["target_version"],
                               plan_digest=preview["plan_digest"],
                               confirm_identity_matches=confirm_identity_matches,
                               confirm_private_additions=confirm_private_additions,
                               confirm_channel_adoption=confirm_channel_adoption, declined_channels=declined_channels,
                               before_stop=lambda: refuse_live_import_job(client))


def server_import(
    archive,
    team="glide-vc",
    execute=False,
    progress=None,
    identity_map=None,
    state_dir=None,
    allow_missing_attachments=False,
    operator_credential=None,
    expected_plan_digest=None,
    confirm_identity_matches=False,
    confirm_private_additions=False,
    confirm_channel_adoption=None, declined_channels=None,
):
    require(
        os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() == 0,
        "server_operator_root_required",
    )
    require(not execute or expected_plan_digest is not None, "server_import_plan_digest_required")
    if expected_plan_digest is not None:
        reviewed_plan_digest(expected_plan_digest)
    with routed(), service_lock() as runtime:
        require(SOCKET.is_socket() and CONFIG.is_file(), "managed_chatapp_required")
        account = pwd.getpwnam("chatapp")
        mapping = _identity_mapping(identity_map)
        with staged_archive(archive, account, runtime) as staged:
            return _staged_import(staged, team, execute, progress, mapping, state_dir,
                                  allow_missing_attachments, operator_credential, account,
                                  expected_plan_digest=expected_plan_digest,
                                  confirm_identity_matches=confirm_identity_matches,
                                  confirm_private_additions=confirm_private_additions,
                                  confirm_channel_adoption=confirm_channel_adoption,
                                  declined_channels=declined_channels)


def _root_owned_read_only(status):
    return status.st_uid == 0 and not status.st_mode & 0o022


def _bundled_mmctl(upstream, version):
    """The mmctl the managed runtime ships, when it is exactly the pinned official build.

    The compatibility proof that runs inside the maintenance window accepts only the
    pinned builds, so the runtime's own client is worth using (no download) only if it is
    that build. Root ownership and a read-only location keep it from being swapped
    between this check and its use.
    """
    try:
        binary = (upstream / "bin/mmctl").resolve(strict=True)
        status = binary.stat()
        if not (stat.S_ISREG(status.st_mode) and _root_owned_read_only(status)
                and _root_owned_read_only(binary.parent.stat())):
            return None
        binary_identity(binary, version)
    except (OSError, MigrationError):
        return None
    return binary


def _installed_client(version, cache, progress):
    try:
        return ensure_mmctl(version, cache=cache, progress=progress)
    except (OSError, subprocess.SubprocessError) as error:
        raise MigrationError("native_client_unavailable", error=type(error).__name__) from error


def _require_verifiable(client, version):
    try:
        binary_identity(client, version)
    except MigrationError as error:
        raise MigrationError("native_client_unverified", version=version,
                             reason=error.details.get("reason")) from error


def _native_client(workspace, version, progress, upstream=None):
    """Settle the one mmctl the whole import uses, before any downtime.

    Runs in the unprivileged worker. The runtime's own client is taken only when it is the
    pinned official build, otherwise the pinned client is installed. The compatibility proof
    inside the maintenance window accepts exactly those builds, so a client it would refuse
    is refused here, with an error that says so, while ChatApp is still running.
    """
    client = None if upstream is None else _bundled_mmctl(upstream, version)
    if client is None:
        client = _installed_client(version, workspace / "native-client", progress)
    _require_verifiable(client, version)
    return client


def _import_in_maintenance(source, team, progress, identity_map, upstream, workspace, account,
                           native_client, allow_missing_attachments, access_token, plan_digest,
                           confirm_identity_matches, confirm_private_additions, original, before_stop=None,
                           confirm_channel_adoption=None, declined_channels=None):
    with _maintenance(progress, before_stop) as backup:
        with _server(upstream, json.loads(original), workspace, account) as local_socket:
            receipt = isolated(account, lambda report: import_archive(
                source,
                "http://127.0.0.1:18074",
                access_token,
                team=team,
                local_socket=local_socket,
                mmctl_binary=native_client,
                execute=True,
                progress=report,
                identity_map=identity_map,
                state_dir=workspace / "import",
                allow_missing_attachments=allow_missing_attachments,
                expected_plan_digest=plan_digest,
                confirm_identity_matches=confirm_identity_matches,
                confirm_private_additions=confirm_private_additions,
                confirm_channel_adoption=confirm_channel_adoption, declined_channels=declined_channels,
            ), progress)
        require(CONFIG.read_bytes() == original, "declared_config_changed")
        receipt.update(backup=backup, public_config_unchanged=True, local_file_limit=LIMIT)
    return receipt


def _prune_workspace(workspace, account):
    """After a successful run drop what only a retry would need; keep what explains the run.

    Every run has a workspace of its own, holding the whole native bundle (attachments included)
    and the client it downloaded. Nothing removed them, so the disk filled until the free-space
    check refused every further import. Receipts, plans, reports and the server log stay.
    """
    targets = [workspace / "native-client", *(workspace / "import").glob("*/mattermost-import.zip")]
    removed = []
    with _as_user(account):
        for target in targets:
            # One item that cannot be removed must not keep the others.
            with contextlib.suppress(OSError):
                shutil.rmtree(target, ignore_errors=True) if target.is_dir() else target.unlink(missing_ok=True)
                if not target.exists():
                    removed.append(str(target.relative_to(workspace)))
    return removed


def _failure_receipt(workspace, account, error):
    """Say what state a run that did not finish left behind; never mask its own error."""
    details = getattr(error, "details", {})
    job = {"job_id": details["job_id"], "job_state": details.get("status")} if "job_id" in details else {}
    with contextlib.suppress(Exception), _as_user(account):
        save_json(workspace / "operator-receipt.json", {
            "status": "failed",
            "error_code": getattr(error, "code", error.__class__.__name__),
            **job,
            "service_restored": _active(SERVICE),
            "workspace": str(workspace),
        })


def _run(
    source,
    team,
    progress,
    identity_map,
    upstream,
    base,
    account,
    allow_missing_attachments,
    access_token=None,
    target_version=None,
    plan_digest=None,
    confirm_identity_matches=False,
    confirm_private_additions=False,
    confirm_channel_adoption=None, declined_channels=None,
    before_stop=None,
):
    with _as_user(account):
        base = private_directory(base)
        workspace = Path(tempfile.mkdtemp(prefix="run-", dir=base))
    original = CONFIG.read_bytes()
    native_client = Path(isolated(
        account, lambda report: _native_client(workspace, target_version, report, upstream), progress))
    try:
        receipt = _import_in_maintenance(
            source, team, progress, identity_map, upstream, workspace, account, native_client,
            allow_missing_attachments, access_token, plan_digest, confirm_identity_matches,
            confirm_private_additions, original, before_stop,
            confirm_channel_adoption=confirm_channel_adoption, declined_channels=declined_channels)
    except BaseException as error:
        _failure_receipt(workspace, account, error)
        raise
    receipt.update(service_restored=_active(SERVICE), workspace=str(workspace),
                   workspace_pruned=_prune_workspace(workspace, account))
    with _as_user(account):
        save_json(workspace / "operator-receipt.json", receipt)
    return receipt
