"""Small command handlers; ordinary exports use stored browser authorizations."""
from __future__ import annotations

import json
import sys
import threading

from . import auth
from .auth_config import provider_config, slack_manifest
from .auth_setup import registration_info, save_public_config
from .wizard_jobs import public_value


def output(value):
    try:
        print(json.dumps(public_value(value), ensure_ascii=False, indent=2))
    except BrokenPipeError:
        # The reader went away. The work is done and its receipt is on disk.
        pass


def setup_command(ns, _log):
    from .wizard import serve
    return serve(open_browser=not ns.no_browser, archive=ns.archive)


def login_command(ns, _log):
    credential = auth.login(ns.provider, workspace=ns.workspace, origin=ns.server,
                            open_browser=not ns.no_browser)
    output({key: credential.get(key) for key in
            ("provider", "user_id", "username", "workspace_id", "workspace_name", "origin")})
    return 0


def status_command(_ns, _log):
    from .build_info import runtime_identity
    output({"tool": runtime_identity(), "profiles": auth.ProfileStore().public_status(),
            "applications": {name: {"ready": provider_config(name)["ready"]}
                             for name in ("slack", "mattermost")}})
    return 0


def logout_command(ns, _log):
    result = auth.logout(ns.provider, workspace=ns.workspace if ns.provider == "slack" else None,
                         origin="https://slack.com" if ns.provider == "slack" else ns.server)
    output(result)
    return 0


def manifest_command(ns, _log):
    manifest = slack_manifest()
    if ns.output:
        with ns.output.expanduser().open("x", encoding="utf-8") as stream:
            json.dump(manifest, stream, indent=2)
            stream.write("\n")
        output({"manifest": str(ns.output)})
    else:
        output(manifest)
    return 0


def configure_command(ns, _log):
    configured = []
    for provider, client_id in (("slack", ns.slack_client_id), ("mattermost", ns.mattermost_client_id)):
        if client_id:
            configured.append(save_public_config(provider, client_id, origin=ns.server, workspace=ns.workspace))
    output({"configured": configured} if configured else registration_info(ns.server))
    return 0


def inspect_command(ns, _log):
    from .archive_input import inspect_archive
    output(inspect_archive(ns.archive))
    return 0


def export_command(ns, log):
    from .exporter import export
    from .wizard_jobs import resumable_output
    credential = auth.ensure("slack", workspace=ns.workspace, browser=not ns.no_browser)
    token = auth.TokenSource("slack", workspace=credential["workspace_id"])
    channels = getattr(ns, "channels", None)
    destination = ns.output or resumable_output(credential["workspace_id"], ns.scope, channels)
    cancelled = threading.Event()
    try:
        report = export(credential["workspace_id"], ns.scope, destination, token=token,
                        progress=log.progress, cancel=cancelled, resume=not ns.no_resume,
                        allow_partial=ns.allow_partial, channels=channels)
    except KeyboardInterrupt:
        cancelled.set()
        raise
    output(report)
    return 0


def import_command(ns, log):
    from .importer import import_archive
    from .migration_common import reviewed_plan_digest
    credential = auth.ensure("mattermost", origin=ns.server, browser=not ns.no_browser)
    settings = {"team": ns.team, "progress": log.progress, "identity_map": ns.identities,
                "allow_missing_attachments": ns.allow_missing_attachments,
                "declined_channels": ns.decline_channel}
    if ns.plan_digest is not None:
        reviewed_plan_digest(ns.plan_digest)
    if ns.dry_run or ns.plan_digest is None:
        preview = import_archive(ns.archive, ns.server, credential["access_token"], execute=False, **settings)
        output(preview)
        if ns.dry_run:
            return 0
        if not preview.get("requires_operator"):
            print("slack-cli: nothing was imported. Review the preview, then run this command again with "
                  "--plan-digest " + preview["plan_digest"] + _flags_still_needed(preview, ns), file=sys.stderr)
        return 2
    # The digest names the preview a person reviewed; import_archive refuses any other plan.
    log.event("operator_confirmed_plan", plan_digest=ns.plan_digest, destination=ns.server)
    result = import_archive(ns.archive, ns.server, credential["access_token"], execute=True,
                            expected_plan_digest=ns.plan_digest,
                            confirm_identity_matches=ns.confirm_identity_matches,
                            confirm_private_additions=ns.confirm_private_channel_additions,
                            confirm_channel_adoption=ns.confirm_channel_adoption, **settings)
    output(result)
    return 0


def _count(number, one, many):
    return str(number) + " " + (one if number == 1 else many)


def _flags_still_needed(preview, ns):
    """What the reviewed plan needs besides its digest and the command did not already carry."""
    matches = len(preview.get("unconfirmed_identity_matches") or [])
    additions = sum(len(row["usernames"]) for row in preview.get("private_channel_additions") or [])
    missing = preview.get("missing_attachments") or 0
    channels = len(preview.get("adoption_candidates") or [])
    wanted = (
        (matches and not ns.confirm_identity_matches,
         "--confirm-identity-matches (after checking the " + _count(matches, "match", "matches") + " listed above)"),
        (additions and not ns.confirm_private_channel_additions,
         "--confirm-private-channel-additions (after checking the " + _count(additions, "addition", "additions")
         + " listed above)"),
        (channels and not ns.confirm_channel_adoption,
         "--confirm-channel-adoption all (after checking the " + _count(channels, "channel", "channels")
         + " listed as adoption_candidates; to refuse one, preview again with --decline-channel ID)"),
        (missing and not ns.allow_missing_attachments,
         "--allow-missing-attachments (" + _count(missing, "file", "files") + " unavailable)"),
    )
    return "".join(" " + text for needed, text in wanted if needed)


def server_import_command(ns, log):
    from .migration_common import require, reviewed_plan_digest
    from .operator_credentials import read_credential
    from .server_import import server_import
    require(not (ns.ssh_host and ns.oauth_stdin), "operator_auth_mode_conflict")
    require(not ns.execute or ns.plan_digest is not None, "server_import_plan_digest_required")
    if ns.plan_digest is not None:
        reviewed_plan_digest(ns.plan_digest)
    settings = {"team": ns.team, "execute": ns.execute, "progress": log.progress,
                "identity_map": ns.identities, "state_dir": ns.state_dir,
                "allow_missing_attachments": ns.allow_missing_attachments,
                "expected_plan_digest": ns.plan_digest,
                "confirm_identity_matches": ns.confirm_identity_matches,
                "confirm_private_additions": ns.confirm_private_channel_additions,
                "confirm_channel_adoption": ns.confirm_channel_adoption,
                "declined_channels": ns.decline_channel}
    if ns.ssh_host:
        from .operator_remote import import_remote
        profile = auth.ensure("mattermost", origin=ns.server, browser=False)
        result = import_remote(ns.archive, credential=profile, host=ns.ssh_host,
                               user=ns.ssh_user, port=ns.ssh_port,
                               executable=ns.remote_executable, **settings)
    else:
        credential = read_credential(sys.stdin.buffer) if ns.oauth_stdin else None
        try:
            result = server_import(ns.archive, operator_credential=credential, **settings)
        finally:
            if credential is not None:
                credential.clear()
    output(result)
    if not ns.execute and result.get("plan_digest"):
        print("slack-cli: nothing was changed. Review the preview, then run this command again with "
              "--execute --plan-digest " + result["plan_digest"] + _flags_still_needed(result, ns), file=sys.stderr)
    return 0


def handoff_command(ns, log):
    from .transfer import transfer_archive
    result = transfer_archive(ns.archive, host=ns.ssh_host, user=ns.ssh_user, port=ns.ssh_port,
                              directory=ns.remote_dir, team=ns.team, progress=log.progress)
    output(result)
    return 0


def convert_command(ns, _log):
    from .direct import convert
    result = convert(ns.archive, ns.identities, ns.output, ns.allow_missing_attachments)
    if result is not None:
        output(result)
    return 0


HANDLERS = {
    "setup": setup_command, "wizard": setup_command, "login": login_command,
    "status": status_command, "logout": logout_command, "manifest": manifest_command,
    "configure": configure_command, "inspect": inspect_command, "export": export_command,
    "import": import_command, "server-import": server_import_command,
    "convert": convert_command, "dm-import": convert_command, "handoff": handoff_command,
}
