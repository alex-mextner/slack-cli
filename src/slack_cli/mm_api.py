"""A bounded authenticated Mattermost API client with resumable upload sessions."""

from __future__ import annotations
import http.client
import hashlib
import json
import re
import socket
import time
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler
from .mm_posts import iter_posts
from .migration_common import MigrationError, require


def _unique_error_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("ambiguous Mattermost error object")
        result[key] = value
    return result


def _empty_user_channels(method, path, content):
    # v12.1.1 getChannelsForUser writes '[' before querying. Its first empty
    # page produces a single AppError object without a closing ']'. Never
    # recover partial channel data, other errors, or other API routes.
    if (method != "GET" or not re.fullmatch(r"/users/[a-z0-9]{26}/channels", path)
            or not content.startswith(b"[")):
        return False
    try:
        error = json.loads(content[1:], object_pairs_hook=_unique_error_object)
    except (ValueError, UnicodeError):
        return False
    fields = {"id", "message", "detailed_error", "request_id", "status_code"}
    if not isinstance(error, dict) or set(error) - fields:
        return False
    if (error.get("id") != "app.channel.get_channels.not_found.app_error"
            or type(error.get("status_code")) is not int or error["status_code"] != 404):
        return False
    return (isinstance(error.get("message"), str)
            and isinstance(error.get("detailed_error"), str)
            and isinstance(error.get("request_id", ""), str))


def _decode_response(method, path, content):
    if not content:
        return None
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        if _empty_user_channels(method, path, content):
            return []
        raise


PUBLIC_WAIT = 3600
MAINTENANCE_WAIT = 24 * 3600
# A poll that fails because the connection or a proxy in front of the server does is retried,
# pausing 2, 4, 8 ... seconds up to POLL_PAUSE, for this many polls in a row (about 4.5 minutes).
POLL_RETRIES = 12
POLL_PAUSE = 30


def _transient(error):
    """A failure of the connection or of a gateway in front of the server, not of the job."""
    if isinstance(error, (OSError, http.client.HTTPException)):
        return True
    return (isinstance(error, MigrationError) and error.code == "mattermost_api_error"
            and (error.details.get("status") or 0) >= 500)


def _lost(error, failures, job_id, status):
    """Count one more failed poll and pause; raise when it is not transient or has gone on too long.

    Giving up is reported as a job that may still be running, never as a failure of the job.
    """
    if not _transient(error):
        raise error
    if failures >= POLL_RETRIES:
        raise MigrationError("native_import_pending", job_id=job_id, status=status,
                             reason="connection_lost") from error
    time.sleep(min(2 ** (failures + 1), POLL_PAUSE))
    return failures + 1


def _report(progress, event):
    """Report progress; a sink that fails (a closed pipe, a full disk) is dropped.

    Losing a progress line must never be able to stop an import that is running well.
    """
    if progress is None:
        return None
    try:
        progress(event)
    except Exception:
        return None
    return progress


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise MigrationError("mattermost_redirect_rejected", status=code)


class LocalConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=120)
        self.path = str(path)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(120)
        self.sock.connect(self.path)


class Mattermost:
    def __init__(
        self, server_url, access_token=None, local_socket=None, native_socket=None
    ):
        parsed = urlsplit(server_url)
        local = parsed.hostname in ("127.0.0.1", "localhost", "::1")
        require(
            parsed.scheme == "https" or (parsed.scheme == "http" and local),
            "mattermost_https_required",
        )
        require(
            not parsed.username
            and not parsed.password
            and not parsed.query
            and not parsed.fragment
            and parsed.path in ("", "/"),
            "invalid_mattermost_origin",
        )
        self.origin = server_url.rstrip("/")
        require(
            not native_socket or (local and access_token and not local_socket),
            "native_socket_requires_authenticated_loopback",
        )
        self.token, self.local_socket, self.native_socket = (
            access_token,
            local_socket,
            native_socket,
        )
        self.opener = build_opener(NoRedirect())

    def request(self, method, path, data=None, raw=False):
        require(path.startswith("/") and not path.startswith("//"), "invalid_api_path")
        body = data if raw else json.dumps(data).encode() if data is not None else None
        headers = {
            "User-Agent": "glide-slack-cli/0.2.0",
            "Accept": "application/json",
            "Content-Type": "application/octet-stream" if raw else "application/json",
        }
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        if self.local_socket:
            return self._local(method, path, body, headers)
        req = Request(
            self.origin + "/api/v4" + path, data=body, headers=headers, method=method
        )
        try:
            with self.opener.open(req, timeout=120) as response:
                content = response.read(64 * 1024 * 1024 + 1)
                require(
                    len(content) <= 64 * 1024 * 1024, "mattermost_response_too_large"
                )
                return _decode_response(method, path, content)
        except HTTPError as error:
            raise MigrationError(
                "mattermost_api_error", status=error.code, path=path.split("?")[0]
            ) from None

    def _local(self, method, path, body, headers):
        connection = LocalConnection(self.local_socket)
        try:
            connection.request(method, "/api/v4" + path, body=body, headers=headers)
            response = connection.getresponse()
            content = response.read(64 * 1024 * 1024 + 1)
            require(
                200 <= response.status < 300,
                "mattermost_api_error",
                status=response.status,
                path=path,
            )
            require(len(content) <= 64 * 1024 * 1024, "mattermost_response_too_large")
            return json.loads(content) if content else None
        finally:
            connection.close()

    def pages(self, path, params=None):
        params, page, seen = dict(params or {}), 0, set()
        while True:
            query = urlencode({**params, "page": page, "per_page": 200})
            rows = self.request("GET", path + "?" + query)
            require(isinstance(rows, list), "invalid_mattermost_page")
            if not rows:
                break
            ids = [row.get("id") or row.get("user_id") for row in rows]
            require(not seen.intersection(ids), "mattermost_repeated_page")
            seen.update(ids)
            yield from rows
            if len(rows) < 200:
                break
            page += 1

    def me(self):
        if self.local_socket:
            return {
                "id": "local-operator",
                "username": "local-operator",
                "roles": "system_admin",
            }
        return self.request("GET", "/users/me")

    def users(self):
        return list(self.pages("/users", {"include_inactive": "true"}))

    def channels(self):
        return list(self.pages("/channels", {"include_deleted": "true"}))

    def members(self, cid):
        return list(self.pages("/channels/" + quote(cid, safe="") + "/members"))

    def posts(self, cid):
        yield from iter_posts(self, cid)

    def upload(self, path, checkpoint, progress=None, binding=None):
        from .mm_upload import upload

        return upload(self, path, checkpoint, progress, binding)

    def _public_download(self, path, headers):
        try:
            return self.opener.open(Request(self.origin + "/api/v4" + path, headers=headers), timeout=120)
        except HTTPError as error:
            raise MigrationError("attachment_download_failed", status=error.code) from None

    def binary_digest(self, path, expected_size):
        headers = {"User-Agent": "glide-slack-cli/0.2.0"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        connection = None
        try:
            if self.local_socket:
                connection = LocalConnection(self.local_socket)
                connection.request("GET", "/api/v4" + path, headers=headers)
                response = connection.getresponse()
                require(
                    response.status == 200,
                    "attachment_download_failed",
                    status=response.status,
                )
            else:
                response = self._public_download(path, headers)
            with response:
                digest, size = hashlib.sha256(), 0
                for block in iter(lambda: response.read(1024 * 1024), b""):
                    size += len(block)
                    require(
                        size <= expected_size, "destination_attachment_size_mismatch"
                    )
                    digest.update(block)
            require(size == expected_size, "destination_attachment_size_mismatch")
            return digest.hexdigest()
        finally:
            if connection:
                connection.close()

    def cancel_job(self, job_id, timeout=60):
        terminal = ("success", "error", "canceled", "warning")
        job = self.request("GET", "/jobs/" + job_id)
        if job.get("status") in terminal:
            return job
        try:
            self.request("POST", "/jobs/" + job_id + "/cancel")
        except MigrationError:
            job = self.request("GET", "/jobs/" + job_id)
            if job.get("status") in terminal:
                return job
            raise
        return self._wait_canceled(job_id, terminal, timeout)

    def _wait_canceled(self, job_id, terminal, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            job = self.request("GET", "/jobs/" + job_id)
            if job.get("status") in terminal:
                return job
            time.sleep(0.5)
        raise MigrationError("native_import_cancel_pending", job_id=job_id)

    def wait_job(self, job_id, progress=None, timeout=None):
        # The isolated maintenance server is torn down when the wait ends, so it may
        # wait much longer than a client of the public service that can come back later.
        timeout = timeout or (MAINTENANCE_WAIT if self.native_socket else PUBLIC_WAIT)
        deadline, previous, status, failures = time.monotonic() + timeout, None, None, 0
        while time.monotonic() < deadline:
            try:
                job = self.request("GET", "/jobs/" + job_id)
            except Exception as error:
                failures = _lost(error, failures, job_id, status)
                continue
            failures = 0
            status = job.get("status")
            if status != previous:
                progress = _report(progress, {
                    "stage": "import",
                    "message": "Mattermost import: " + str(status),
                    "status": "running",
                })
            if status in ("success", "error", "canceled", "warning"):
                require(
                    status == "success",
                    "native_import_failed",
                    job_id=job_id,
                    status=status,
                )
                return job
            previous = status
            time.sleep(1)
        raise MigrationError("native_import_pending", job_id=job_id, status=status)
