"""Background migration jobs and resumable, private progress records."""
from __future__ import annotations

from datetime import datetime
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
import threading
import time

from . import auth
from .auth_config import DEFAULT_MM_ORIGIN, DEFAULT_WORKSPACE, canonical_origin
from .operator_command import UNTRANSFERRED, UNTRANSFERRED_NOTE, server_import_command


def state_root():
    base = Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local" / "state")))
    path = base / "glide-slack-cli"
    if path.is_symlink():
        raise ValueError("Migration state directory must not be a symbolic link.")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.chmod(0o700)
    return path


def _downloads():
    directory = Path.home() / "Downloads"
    return directory if directory.is_dir() else Path.home()


def resumable_output(workspace, scope, channels=None):
    """Where a command without --output saves: the same file each time, so running it again resumes.

    A finished archive is never overwritten; the next export then gets the next number.
    """
    selected = "-selected-" + hashlib.sha256(",".join(sorted(set(channels))).encode()).hexdigest()[:8] if channels else ""
    name = "slack-archive-" + workspace + "-" + scope + selected
    number, path = 1, _downloads() / (name + ".zip")
    while path.exists() or path.is_symlink():
        number += 1
        path = _downloads() / (name + "-" + str(number) + ".zip")
    return path


def default_output():
    return str(_downloads() / ("slack-archive-" + datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(4) + ".zip"))


def safe_text(value):
    text = str(value)
    text = re.sub(r"xox[a-zA-Z0-9.]*-[A-Za-z0-9-]+", "[redacted]", text)
    text = re.sub(r"(?i)Bearer\s+[^\s\"']+", "Bearer [redacted]", text)
    text = re.sub(r"(?i)((?:access_token|refresh_token|client_secret|code_verifier)\s*[:=]\s*)[^\s,}]+",
                  r"\1[redacted]", text)
    return "".join(char for char in text[:1600] if char in "\n\t" or ord(char) >= 32)


def public_value(value):
    if isinstance(value, dict):
        hidden = {"access_token", "refresh_token", "client_secret", "code_verifier", "authorization", "token"}
        return {str(key): public_value(item) for key, item in value.items() if str(key).lower() not in hidden}
    if isinstance(value, (tuple, list)):
        return [public_value(item) for item in value]
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, str):
        return safe_text(value)
    return value


# Details name the item that failed: identifiers, times, counts and paths of private
# reports. They never carry message text, and public_value redacts any token-like value.
SAFE_DETAILS = (
    "job_id", "status", "count", "receipt", "server_command", "server_command_note", "archive_bytes", "server_limit",
    "action", "slack_id", "workspace_id", "channel_id", "source_key",
    "channel_ids", "destination_name", "file_id", "ts", "thread_ts", "source_channel", "source_ts",
    "timestamp", "reason", "name", "member", "members", "command", "report", "path", "target_user_id",
    "user_id", "fields", "missing_count", "extra_count", "upload_id", "limit", "bytes", "version",
    "platform", "exit_code", "error", "errors", "username", "unvouched_channels",
)
MAX_DETAIL_ITEMS = 20
# A bound on what is read back, not on what is saved: job state without its result stays far below it.
MAX_SAVED_JOB = 4 * 1024 * 1024
RESULT_FILE = "last-job-result.json"
# The yes/no answers a start carries, each with the question it answers.
CHOICES = (
    ("allow_missing_attachments", "Choose whether to accept the listed missing files."),
    ("confirm_identity_matches", "Choose whether you checked the matched accounts."),
    ("confirm_private_additions", "Choose whether you checked the people added to private channels."),
)


def safe_error_details(exc):
    details = getattr(exc, "details", {})
    if not isinstance(details, dict):
        return {}
    chosen = {key: details[key] for key in SAFE_DETAILS if key in details}
    for key, value in chosen.items():
        if isinstance(value, (set, frozenset)):
            value = sorted(value, key=str)
        if isinstance(value, (list, tuple)):
            chosen[key] = list(value)[:MAX_DETAIL_ITEMS]
    return public_value(chosen)


def _channel_list(value):
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(item, str) and re.fullmatch(r"[a-z0-9]{26}", item) for item in value):
        raise ValueError("Choose existing channels from the preview's list.")
    return sorted(set(value)) or None


class MigrationJobs:
    def __init__(self, store, *, root=None, initial_archive=None):
        self.store = store
        self.root = Path(root) if root else state_root()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.root.chmod(0o700)
        self.lock = threading.RLock()
        self.cancelled = threading.Event()
        self.worker = None
        self.log = None
        self._saved_result = self._saved_selection = None
        self.parameters = {"workspace": DEFAULT_WORKSPACE, "scope": "dm", "output": default_output(),
                           "source": "slack", "selection_id": secrets.token_hex(16),
                           "server_url": DEFAULT_MM_ORIGIN, "team": "glide-vc",
                           "archive": str(initial_archive or ""), "ssh_host": "", "ssh_user": "",
                           "ssh_port": None, "ssh_directory": ""}
        self.job = {"status": "idle", "stage": "ready", "events": [], "cancellable": False}
        self._restore()
        if initial_archive:
            self.parameters.update(archive=str(initial_archive), source="archive", selection_id=secrets.token_hex(16))
            self.job = {"status": "idle", "stage": "ready", "events": [], "cancellable": False}

    def _restore(self):
        path = self.root / "last-job.json"
        if not path.exists() or path.is_symlink() or path.stat().st_size > MAX_SAVED_JOB:
            return
        try:
            saved = json.loads(path.read_text())
            self.parameters.update(saved.get("parameters", {}))
            self.job = saved.get("job", self.job)
            self._restore_result()
            if self.job.get("status") == "running":
                self.job.update(status="interrupted", cancellable=False)
        except (OSError, ValueError, TypeError):
            return

    def snapshot(self):
        with self.lock:
            return copy.deepcopy({"job": self.job, "parameters": self.parameters})

    def start(self, kind, values):
        if kind not in ("export", "prepare", "import", "handoff"):
            raise ValueError("Choose export, prepare, or import.")
        with self.lock:
            if self.worker and self.worker.is_alive():
                raise ValueError("A migration task is already running.")
            self._validate_selection(values)
            parameters = self._parameters(values)
            if kind == "export" and parameters["source"] != "slack":
                raise ValueError("Choose Export from Slack before creating a new archive.")
            operator_plan = self.job.get("result") or self.job.get("operator_plan")
            if kind == "handoff":
                from .transfer import destination
                destination(parameters["ssh_host"], parameters.get("ssh_user"),
                            parameters.get("ssh_port"), parameters["ssh_directory"])
                if not parameters.get("archive"):
                    raise ValueError("Choose a completed private archive before transfer.")
            if kind == "import":
                self._require_preview(parameters)
                parameters["expected_plan_digest"] = self.job["result"]["plan_digest"]
            parameters["selection_id"] = secrets.token_hex(16)
            # A confirmation applies to this start only; it is never remembered.
            confirmed = parameters.pop("confirm_identity_matches", False)
            private = parameters.pop("confirm_private_additions", False)
            channels = parameters.pop("confirm_channel_adoption", None)
            self.parameters = parameters
            self.cancelled.clear()
            self._new_log(kind)
            self.job = {"status": "running", "kind": kind, "stage": "starting", "events": [],
                        "started_at": time.time(), "cancellable": kind != "import",
                        "log_path": self.log, "can_resume": kind in ("export", "prepare")}
            if kind == "handoff":
                self.job["operator_plan"] = operator_plan
            self._persist()
            self.worker = threading.Thread(target=self._run, args=(kind, parameters, confirmed, private, channels),
                                           name="slack-cli-migration", daemon=True)
            self.worker.start()

    def _validate_selection(self, values):
        requested = values.get("selection_id")
        if requested is not None and requested != self.parameters["selection_id"]:
            raise ValueError("The history selection changed in another window. Refresh before starting.")

    def _source_choice(self, result):
        if result["source"] not in ("slack", "archive"):
            raise ValueError("Choose Export from Slack or Use a saved archive.")
        if result["source"] == "slack":
            result["archive"] = ""
        elif not result.get("archive"):
            raise ValueError("Choose a saved archive before preparing or transferring it.")

    def _parameters(self, values):
        allowed = ("workspace", "scope", "output", "server_url", "team", "archive", "source", "identity_map",
                   "allow_missing_attachments", "confirm_identity_matches", "confirm_private_additions", "confirm_channel_adoption",
                   "declined_channels", "ssh_host", "ssh_user",
                   "ssh_port", "ssh_directory")
        result = dict(self.parameters)
        result.update({key: values[key] for key in allowed if key in values})
        for key in ("confirm_channel_adoption", "declined_channels"):
            result[key] = _channel_list(result.get(key))
        self._source_choice(result)
        if result["scope"] not in ("dm", "all"):
            raise ValueError("Choose personal conversations or all available conversations.")
        result["server_url"] = canonical_origin(result["server_url"])
        for key, question in CHOICES:
            if type(result.get(key, False)) is not bool:
                raise ValueError(question)
        for key in ("output", "archive"):
            if result.get(key):
                result[key] = str(Path(result[key]).expanduser().absolute())
        if not re.fullmatch(r"T[A-Z0-9]{6,32}", result["workspace"]):
            raise ValueError("Enter a Slack workspace ID beginning with T.")
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,63}", result["team"]):
            raise ValueError("Enter the Mattermost team's URL name.")
        return result

    def _require_preview(self, parameters):
        if self.job.get("status") != "preview":
            raise ValueError("Prepare and review the import first.")
        result = self.job.get("result", {})
        if result.get("requires_operator") or not result.get("plan_digest"):
            raise ValueError("This archive needs the managed server operator before import.")
        binding = ("source", "archive", "server_url", "team", "workspace", "identity_map", "declined_channels")
        if any(parameters.get(key) != self.parameters.get(key) for key in binding):
            raise ValueError("The import settings changed. Prepare a fresh preview first.")
        if result.get("unconfirmed_identity_matches") and parameters.get("confirm_identity_matches") is not True:
            raise ValueError("Check the accounts matched by the archive's email before importing.")
        if result.get("private_channel_additions") and parameters.get("confirm_private_additions") is not True:
            raise ValueError("Check the people who will be added to private channels that already exist before importing.")
        listed = {row["channel_id"] for row in result.get("adoption_candidates") or []}
        if listed != set(parameters.get("confirm_channel_adoption") or []):
            raise ValueError("Check each existing channel the preview lists, or decline it, before importing.")

    def _new_log(self, kind):
        descriptor, name = tempfile.mkstemp(prefix="slack-cli-" + kind + "-", suffix=".log")
        os.fchmod(descriptor, 0o600)
        os.close(descriptor)
        self.log = name

    def progress(self, event):
        permitted = ("stage", "status", "message", "completed", "total", "bytes", "channel",
                     "messages", "files", "downloaded", "unavailable", "resumed", "wait_seconds",
                     "retry_in_seconds", "completed_files", "total_files", "total_bytes", "profiles",
                     "channel_id", "custom_emoji", "attempt")
        cleaned = public_value({key: event[key] for key in permitted if key in event})
        with self.lock:
            self.job["stage"] = cleaned.get("stage", self.job["stage"])
            self.job["progress"] = cleaned
            self.job["events"] = [*self.job["events"][-39:], cleaned]
            self._persist()
            self._log(cleaned)

    def _run(self, kind, parameters, confirmed=False, private=False, channels=None):
        try:
            if kind == "handoff":
                self._transfer(parameters)
                return
            if kind in ("export", "prepare"):
                archive = self._source_archive(parameters, export_only=kind == "export")
                self.parameters["archive"] = str(archive)
                if kind == "export":
                    self._finish_export(archive)
                    return
            self._import(kind == "import", self.parameters, confirmed, private, channels)
        except Exception as exc:
            self._failed(exc)

    def _source_archive(self, parameters, *, export_only):
        from .exporter import export
        if not export_only and parameters["source"] == "archive":
            return Path(parameters["archive"])
        credential = auth.ensure("slack", workspace=parameters["workspace"], browser=False, store=self.store)
        output = Path(parameters["output"])
        token = auth.TokenSource("slack", workspace=credential["workspace_id"], store=self.store)
        report = export(credential["workspace_id"], parameters["scope"], output, token=token,
                        progress=self.progress, cancel=self.cancelled, resume=True)
        with self.lock:
            self.job["export_report"] = public_value(report)
            self.job["archive"] = str(output)
            self.parameters.update(archive=str(output), source="archive", selection_id=secrets.token_hex(16))
            self._persist()
        return output

    def _finish_export(self, archive):
        from .archive_input import inspect_archive
        summary = inspect_archive(archive)
        status = "completed" if summary.get("export_state") == "complete" else "completed_with_exceptions"
        with self.lock:
            self.job.update(status=status, stage="exported", archive=str(archive), summary=summary,
                            cancellable=False, can_resume=False)
            self._persist()
            self._log({"stage": "exported", "status": status, "messages": summary["messages"]})

    def _import(self, execute, parameters, confirmed=False, private=False, channels=None):
        from .archive_input import inspect_archive
        from .importer import import_archive
        archive = Path(parameters["archive"])
        summary = inspect_archive(archive)
        credential = auth.ensure("mattermost", origin=parameters["server_url"], browser=False, store=self.store)
        self.progress({"stage": "importing" if execute else "preview", "message": "Preparing Mattermost import"})
        with self.lock:
            self.job["cancellable"] = False
        result = import_archive(archive, parameters["server_url"], credential["access_token"],
                                team=parameters["team"], progress=self.progress,
                                identity_map=parameters.get("identity_map"), execute=execute,
                                allow_missing_attachments=parameters.get("allow_missing_attachments", False),
                                expected_plan_digest=parameters.get("expected_plan_digest") if execute else None,
                                confirm_identity_matches=confirmed and execute,
                                confirm_private_additions=private and execute,
                                confirm_channel_adoption=channels if execute else None,
                                declined_channels=parameters.get("declined_channels"))
        if result.get("source_updates") and not result.get("server_command"):
            result["server_command"] = server_import_command(UNTRANSFERRED, parameters["team"])
            result["server_command_note"] = UNTRANSFERRED_NOTE
        with self.lock:
            status = "completed" if execute else "preview"
            if execute and (summary.get("unavailable") or result.get("status") == "complete_with_exceptions"):
                status = "completed_with_exceptions"
            self.job.update(status=status, stage="imported" if execute else "preview", summary=summary,
                            result=public_value(result), archive=str(archive), cancellable=False, can_resume=False)
            self._persist()
            self._log({"stage": self.job["stage"], "status": status})

    def _transfer(self, parameters):
        from .transfer import transfer_archive
        result = transfer_archive(parameters["archive"], host=parameters["ssh_host"],
                                  user=parameters.get("ssh_user", ""), port=parameters.get("ssh_port"),
                                  directory=parameters["ssh_directory"], team=parameters["team"],
                                  progress=self.progress, cancel=self.cancelled)
        with self.lock:
            self.job.update(status="transferred", stage="handoff_complete", result=public_value(result),
                            archive=parameters["archive"], cancellable=False, can_resume=False)
            self._persist()
            self._log({"stage": "handoff_complete", "status": "transferred", "bytes": result["bytes"]})

    def _finished_export_summary(self):
        """What a finished export holds, when this job produced one and a later step failed."""
        archive = self.job.get("archive") if self.job.get("export_report") else None
        if not archive:
            return None
        from .archive_input import inspect_archive
        try:
            return inspect_archive(archive)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError):
            return {}

    def _failed(self, exc):
        cancelled = exc.__class__.__name__ == "ExportCancelled" or self.cancelled.is_set()
        summary = None if cancelled else self._finished_export_summary()
        with self.lock:
            if summary is not None:
                # The archive is complete and saved; only the step after it failed.
                self.job.update(archive_ready=True, summary=summary or self.job.get("summary"))
            status = "cancelled" if cancelled else "error"
            if getattr(exc, "code", None) == "native_import_pending":
                status = "import_pending"  # left running on purpose: not a failure, not safe to repeat
            self.job.update(status=status, cancellable=False,
                            error=safe_text(exc), error_code=getattr(exc, "code", exc.__class__.__name__),
                            error_details=safe_error_details(exc))
            self._persist()
            self._log({"stage": self.job.get("stage"), "status": self.job["status"],
                       "error_code": self.job["error_code"], "details": self.job["error_details"]})

    def cancel(self):
        with self.lock:
            if not self.job.get("cancellable"):
                raise ValueError("The server import has started and must finish before another task.")
            self.cancelled.set()
            self.job["message"] = "Stopping after the current safe checkpoint."
            self._persist()

    def new_export(self):
        with self.lock:
            if self.worker and self.worker.is_alive():
                raise ValueError("Finish the current task before starting a new archive.")
            parent = Path(self.parameters["output"]).parent
            self.parameters["output"] = str(parent / Path(default_output()).name)
            self.parameters.update(archive="", source="slack", selection_id=secrets.token_hex(16))
            self.parameters.pop("expected_plan_digest", None)
            self.job = {"status": "idle", "stage": "ready", "events": [], "cancellable": False}
            self._persist()
            return copy.deepcopy(self.parameters)

    def _restore_result(self):
        """Read the reviewed result back; without it a preview cannot be confirmed any more."""
        if not self.job.pop("result_saved", False):
            return
        path = self.root / RESULT_FILE
        try:
            if path.is_symlink():
                raise ValueError("unexpected link")
            saved = json.loads(path.read_text())
            if saved["selection_id"] != self.parameters["selection_id"]:
                raise ValueError("another selection")
            self.job["result"] = saved["result"]
        except (OSError, ValueError, TypeError, KeyError):
            if self.job.get("status") == "preview":
                self.job.update(status="interrupted", cancellable=False,
                                error="The saved preview could not be read. Prepare the migration again.")

    def _persist(self):
        # The result of a whole workspace is megabytes and progress is saved on every event, so it
        # has a file of its own that is written once.
        job = {key: value for key, value in self.job.items() if key != "result"}
        result = self.job.get("result")
        if result is not None:
            if result is not self._saved_result or self.parameters["selection_id"] != self._saved_selection:
                self._write(RESULT_FILE, {"selection_id": self.parameters["selection_id"], "result": result})
                self._saved_result, self._saved_selection = result, self.parameters["selection_id"]
            job["result_saved"] = True
        self._write("last-job.json", {"parameters": self.parameters, "job": job})

    def _write(self, name, value):
        descriptor, temporary = tempfile.mkstemp(prefix=".last-job-", dir=self.root)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(public_value(value), stream, ensure_ascii=False)
            os.replace(temporary, self.root / name)
        finally:
            Path(temporary).unlink(missing_ok=True)

    def _log(self, event):
        if self.log:
            with open(self.log, "a", encoding="utf-8") as stream:
                stream.write(json.dumps({"at": time.time(), **event}, ensure_ascii=False) + "\n")
