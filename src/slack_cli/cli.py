"""Friendly command entry point, with private progress journals."""
from __future__ import annotations

import argparse
from importlib.metadata import PackageNotFoundError, version
import json
import os
from pathlib import Path
import sys
import zipfile

from .auth_config import DEFAULT_MM_ORIGIN, DEFAULT_WORKSPACE
from .run_log import RunLog
from .wizard_jobs import default_output, safe_text, safe_error_details

PREFIX = "slack-archive/"
MAX_LINE = 16 * 1024 * 1024


def installed_version():
    try:
        return version("glide-slack-cli")
    except PackageNotFoundError:
        return "0.2.0"


class SafeArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        super().error(safe_text(message))


def parser():
    p = SafeArgumentParser(prog="slack-cli", description="Export Slack history and attachments; migrate to Mattermost.")
    p.add_argument("--version", action="version", version="slack-cli " + installed_version())
    commands = p.add_subparsers(dest="command")
    _setup_parser(commands)
    _account_parsers(commands)
    _export_parser(commands)
    _import_parsers(commands)
    _handoff_parser(commands)
    _utility_parsers(commands)
    return p


def _setup_parser(commands):
    p = commands.add_parser("setup", aliases=["wizard"], help="open the friendly migration window (default)")
    p.add_argument("--no-browser", action="store_true", help="print the private local window link")
    p.add_argument("--archive", type=Path, help="start with an existing Slack ZIP archive")


def _account_parsers(commands):
    for command in ("login", "logout"):
        p = commands.add_parser(command, help=command + " a Slack or Mattermost account")
        p.add_argument("provider", choices=("slack", "mattermost"))
        p.add_argument("--workspace", default=DEFAULT_WORKSPACE)
        p.add_argument("--server", default=None if command == "logout" else DEFAULT_MM_ORIGIN)
        p.add_argument("--no-browser", action="store_true")
    commands.add_parser("status", help="show connected account identities without credentials")
    p = commands.add_parser("configure", help="one-time public application registration settings")
    p.add_argument("--slack-client-id")
    p.add_argument("--mattermost-client-id")
    p.add_argument("--workspace", default=DEFAULT_WORKSPACE)
    p.add_argument("--server", default=DEFAULT_MM_ORIGIN)


def _export_parser(commands):
    p = commands.add_parser("export", help="sign in and save messages, threads, reactions and attachments")
    p.add_argument("--workspace", default=DEFAULT_WORKSPACE)
    p.add_argument("--scope", choices=("all", "dm"), default="dm")
    p.add_argument("--channel", dest="channels", action="append", metavar="ID",
                   help="export an exact conversation ID; repeat to select more (scope still applies)")
    p.add_argument("--output", type=Path, default=Path(default_output()))
    p.add_argument("--no-browser", action="store_true", help="require an existing connected account")
    p.add_argument("--no-resume", action="store_true", help="require a fresh checkpoint and output path")
    p.add_argument("--allow-partial", action="store_true", help="explicitly package a marked partial archive")


def _approval_arguments(parser, action):
    parser.add_argument("--plan-digest", metavar="DIGEST",
                        help="the plan_digest printed by the preview you reviewed; " + action + " runs only that exact plan")
    parser.add_argument("--confirm-identity-matches", action="store_true",
                        help="confirm the authors the preview lists as matched to existing accounts only by the email the archive claims")


def _import_parsers(commands):
    p = commands.add_parser("import", help="preview and run native Mattermost historical import")
    p.add_argument("archive", type=Path)
    p.add_argument("--server", default=DEFAULT_MM_ORIGIN)
    p.add_argument("--team", default="glide-vc")
    p.add_argument("--identities", type=Path)
    p.add_argument("--dry-run", action="store_true", help="only produce the import preview")
    p.add_argument("--no-browser", action="store_true", help="require an existing connected account")
    p.add_argument("--allow-missing-attachments", action="store_true")
    _approval_arguments(p, "import")
    p = commands.add_parser("server-import", help="managed server operator: preview or execute local native import")
    p.add_argument("archive", type=Path)
    p.add_argument("--team", default="glide-vc")
    p.add_argument("--identities", type=Path)
    p.add_argument("--state-dir", type=Path)
    p.add_argument("--execute", action="store_true", help="explicitly execute the managed maintenance import")
    p.add_argument("--allow-missing-attachments", action="store_true")
    _approval_arguments(p, "execution")
    p.add_argument("--oauth-stdin", action="store_true", help="operator pipe input; never paste tokens")
    p.add_argument("--ssh-host", help="run on this explicitly selected existing SSH host")
    p.add_argument("--ssh-user", default="", help="existing operator SSH account")
    p.add_argument("--ssh-port", type=int, help="override the existing SSH configuration port")
    p.add_argument("--remote-executable", default="slack-cli", help="installed server slack-cli path")
    p.add_argument("--server", default=DEFAULT_MM_ORIGIN, help="origin of the connected administrator profile")


def _handoff_parser(commands):
    p = commands.add_parser("handoff", help="transfer a private archive using explicitly selected existing SSH access")
    p.add_argument("archive", type=Path)
    p.add_argument("--ssh-host", required=True, help="existing host name or SSH configuration alias")
    p.add_argument("--ssh-user", default="", help="existing SSH user, or use the configured user")
    p.add_argument("--ssh-port", type=int, help="override the port from SSH configuration")
    p.add_argument("--remote-dir", required=True, help="absolute private server directory, owned by that SSH user")
    p.add_argument("--team", default="glide-vc")


def _utility_parsers(commands):
    p = commands.add_parser("inspect", help="validate and summarize a local Slack ZIP archive")
    p.add_argument("archive", type=Path)
    p = commands.add_parser("manifest", help="print the public Slack PKCE application manifest")
    p.add_argument("--output", type=Path, help="write the manifest to a new JSON file")
    for command in ("convert", "dm-import"):
        p = commands.add_parser(command, help="offline existing-user DM archive conversion")
        p.add_argument("--archive", required=True, type=Path)
        p.add_argument("--identities", required=True, type=Path)
        p.add_argument("--output", required=True, type=Path)
        p.add_argument("--allow-missing-attachments", action="store_true")


def _stderr(text):
    try:
        print(text, file=sys.stderr)
    except OSError:
        pass


def _expected_failures():
    """What a person can run into that is not a bug. Imported late so --help stays fast."""
    import http.client
    import sqlite3
    import subprocess
    return (ValueError, OSError, RuntimeError, KeyError, TypeError, zipfile.BadZipFile,
            subprocess.SubprocessError, sqlite3.Error, http.client.HTTPException)


def _program(command):
    first = command[0] if isinstance(command, (list, tuple)) and command else str(command).split(" ")[0]
    return Path(str(first)).name or "a helper program"


def _failure_sentence(exc):
    """A next step for failures that come from outside the tool; the error's own text otherwise."""
    import http.client
    import sqlite3
    import subprocess
    if isinstance(exc, subprocess.TimeoutExpired):
        return (_program(exc.cmd) + " did not finish within " + format(exc.timeout, "g") +
                " seconds. Run the command again; if it keeps happening, check that program or service.")
    if isinstance(exc, subprocess.CalledProcessError):
        return (_program(exc.cmd) + " failed with exit status " + str(exc.returncode) + ". Check that it is "
                "installed and that this account may run it, then run the command again.")
    if isinstance(exc, sqlite3.Error):
        return ("the saved export progress could not be read (" + type(exc).__name__ + "). Close any other "
                "slack-cli using the same archive, or export to a new file.")
    if isinstance(exc, http.client.HTTPException):
        return "the connection ended before a whole answer arrived. Run the command again; completed work is kept."
    return safe_text(exc)


def main(argv=None):
    os.umask(0o077)
    argv = list(sys.argv[1:] if argv is None else argv)
    from .cli_actions import HANDLERS
    label = argv[0] if argv and argv[0] in HANDLERS else "setup" if not argv else "help"
    with RunLog(label) as log:
        try:
            ns = parser().parse_args(argv or ["setup"])
            result = HANDLERS[ns.command](ns, log)
            log.exit_code = result
            return result
        except KeyboardInterrupt:
            _stderr("slack-cli: stopped; unfinished exports retain their checkpoint.")
            log.exit_code = 130
            return 130
        except _expected_failures() as exc:
            log.exit_code = 1
            details = safe_error_details(exc)
            log.event("error", code=getattr(exc, "code", exc.__class__.__name__), details=details)
            if details:
                _stderr(json.dumps(details, ensure_ascii=False))
            _stderr("slack-cli: " + _failure_sentence(exc))
            return 1


# Kept as small source-compatible helpers for earlier archive readers.
def inspect(path):
    from .archive_input import inspect_archive
    return inspect_archive(path)


def digest(path):
    from .migration_common import digest_file
    return digest_file(path)


def converter_dir():
    return Path(__file__).parent


def read_json(archive, name):
    info = archive.getinfo(PREFIX + name)
    if info.file_size > MAX_LINE:
        raise ValueError("oversized metadata")
    return json.loads(archive.read(info))


def message_lines(archive):
    with archive.open(PREFIX + "messages.jsonl") as stream:
        while raw := stream.readline(MAX_LINE + 1):
            if len(raw) > MAX_LINE:
                raise ValueError("oversized message")
            yield raw


if __name__ == "__main__":
    raise SystemExit(main())
