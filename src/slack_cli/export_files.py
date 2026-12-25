"""Verified authenticated attachments, source representations and custom emoji."""
from __future__ import annotations

import errno
import hashlib
from http.client import IncompleteRead
import json
import os
from pathlib import Path
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, build_opener

from .export_api import FileUnavailable, SlackAPIError, retry_delay, validate_file_url
from .export_records import encode
from .http_common import USER_AGENT, NoRedirect
from .migration_common import digest_file
from .export_canvas import (CanvasHTML, CanvasRevisionChanged, canvas_cached,
                            canvas_properties, canvas_source, is_canvas)
from .export_video import (VideoRevisionChanged, is_slack_video, video_cached,
                           video_opener, video_prefix, video_probe, video_properties,
                           video_source, video_transfer_info)

FILE_GONE = {"file_not_found", "file_deleted", "access_denied", "not_allowed",
             "no_permission", "file_access_denied"}
EMOJI_HOSTS = frozenset({"emoji.slack-edge.com", "a.slack-edge.com"})


def safe_name(name):
    name = re.sub(r"[^a-zA-Z0-9._-]", "_", str(name)).strip(".")[:160]
    if not name or name.upper().split(".")[0] in {"CON", "PRN", "AUX", "NUL", "COM1", "LPT1"}:
        name = "attachment_" + name
    return name


def metadata_revision(info):
    keys = ("id", "size", "updated", "edit_timestamp", "mode", "is_external", "filetype", "source")
    return hashlib.sha256(encode({key: info.get(key) for key in keys}).encode()).hexdigest()


def resolve_file(api, original):
    fid = original["id"]
    try:
        current = api.call("files.info", file=fid)["file"]
    except SlackAPIError as error:
        if error.code not in FILE_GONE:
            raise
        raise FileUnavailable(error.code) from None
    if current.get("id") != fid:
        raise RuntimeError("Slack returned mismatched file metadata")
    info = {**original, **current}
    if "subtype" not in current:
        info.pop("subtype", None)
    if info.get("is_external") or info.get("mode") == "external" or info.get("filetype") == "remote":
        raise FileUnavailable("external_link_not_hosted_by_slack")
    if info.get("is_tombstoned") or info.get("mode") in {"tombstone", "hidden_by_limit"}:
        raise FileUnavailable("file_deleted_or_retention_limited")
    url = info.get("url_private_download") or info.get("url_private")
    if not url:
        raise FileUnavailable("no_original_download_available")
    try:
        validate_file_url(url)
    except ValueError:
        raise FileUnavailable("unexpected_original_file_host") from None
    return info, url


def partial_metadata(path, revision):
    sidecar = Path(str(path) + ".json")
    if not sidecar.exists():
        return {}
    try:
        value = json.loads(sidecar.read_text())
    except (ValueError, OSError):
        return {}
    return value if value.get("revision") == revision else {}


def response_range(response, offset):
    status = response.getcode()
    if status == 200:
        return 0
    if status != 206:
        raise RuntimeError("unexpected Slack file response status")
    match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+|\*)", response.headers.get("Content-Range", ""))
    if not match or int(match[1]) != offset or int(match[2]) < offset:
        raise RuntimeError("invalid partial file response")
    return offset


class ShortBody(RuntimeError):
    """A body ended before its declared length; the bytes received so far are a valid prefix."""


def write_partial(response, path, offset, info, revision, progress):
    canvas = CanvasHTML(response) if is_canvas(info) else None
    start = response_range(response, offset)
    sidecar = Path(str(path) + ".json")
    sidecar.write_text(encode({"revision": revision, "etag": response.headers.get("ETag")}))
    sidecar.chmod(0o600)
    received = 0
    expected = canvas.expected if canvas else info.get("size")
    with path.open("ab" if start else "wb") as stream:
        path.chmod(0o600)
        while True:
            progress.check()
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            if canvas:
                canvas.feed_bytes(chunk)
            stream.write(chunk)
            received += len(chunk)
            progress.emit("attachments", file_id=info["id"], bytes=start + received,
                          total_bytes=expected)
        stream.flush()
        os.fsync(stream.fileno())
    length = response.headers.get("Content-Length")
    if length is not None and received != int(length):
        raise ShortBody("attachment response ended before its declared length")
    if canvas:
        canvas.finish(response, received)
    elif isinstance(expected, int) and start + received != expected:
        raise RuntimeError("attachment size differs from current Slack metadata")
    return start + received


def download_once(opener, url, part, info, revision, progress):
    previous = {} if is_canvas(info) else partial_metadata(part, revision)
    offset = part.stat().st_size if part.exists() and previous.get("etag") else 0
    expected = None if is_canvas(info) else info.get("size")
    if isinstance(expected, int) and offset > expected:
        offset = 0
    if isinstance(expected, int) and offset == expected and offset > 0:
        return offset
    headers = {"Range": f"bytes={offset}-", "If-Range": previous["etag"]} if offset else {}
    with opener(url, headers=headers) as response:
        return write_partial(response, part, offset, info, revision, progress)


def transient_file_retry(error, attempt):
    if getattr(error, "errno", None) in {errno.ENOSPC, errno.EDQUOT, errno.EACCES}:
        raise RuntimeError("attachment storage is full or not writable; correct it and resume") from None
    if attempt == 5:
        raise RuntimeError("attachment network retries exhausted; progress retained") from None
    return min(60, 2 ** attempt)


def incomplete_file_retry(error, attempt, part):
    from .export_api import ExportCancelled
    if isinstance(error, (ExportCancelled, FileUnavailable, CanvasRevisionChanged, VideoRevisionChanged)) or attempt == 5:
        raise error
    # http.client reports a Content-Length body cut short as a clean end of data. The
    # prefix was flushed and its validators saved, so the next attempt resumes with a
    # Range request; any other failure means the bytes on disk cannot be trusted.
    if not isinstance(error, ShortBody):
        part.unlink(missing_ok=True)
    return min(30, 2 ** attempt)


def transfer(opener, url, destination, info, progress, *, before_publish=None):
    part = Path(str(destination) + ".part")
    revision = metadata_revision(info)
    for attempt in range(6):
        try:
            size = download_once(opener, url, part, info, revision, progress)
            digest = digest_file(part, progress)
            if before_publish:
                before_publish()
            part.replace(destination)
            Path(str(part) + ".json").unlink(missing_ok=True)
            return size, digest
        except HTTPError as error:
            try:
                delay = file_http_error(error, attempt)
            finally:
                error.close()
        except (URLError, TimeoutError, ConnectionError, OSError, IncompleteRead) as error:
            delay = transient_file_retry(error, attempt)
        except RuntimeError as error:
            delay = incomplete_file_retry(error, attempt, part)
        progress.pause(delay, file_id=info["id"], attempt=attempt + 1)
    raise RuntimeError("attachment retries exhausted")


def file_http_error(error, attempt):
    if error.code in {403, 404, 410, 451}:
        raise FileUnavailable("http_" + str(error.code)) from None
    if error.code == 401:
        raise RuntimeError("Slack file authorization expired; authorize again and resume") from None
    if error.code not in {429, 500, 502, 503, 504} or attempt == 5:
        raise RuntimeError(f"Slack file HTTP {error.code}; progress retained") from None
    return retry_delay(error.headers) if error.code == 429 else min(60, 2 ** attempt)


def cached_file(row, destination, revision, progress=None):
    if not row or not destination.is_file() or destination.is_symlink():
        return False
    return (row.get("available") and row.get("source_revision") == revision
            and destination.stat().st_size == row.get("bytes")
            and digest_file(destination, progress) == row.get("sha256"))


def save_file_result(state, fid, result):
    with state.transaction():
        state.connection.execute("UPDATE files SET result=? WHERE id=?", (encode(result), fid))
        if not result["available"]:
            state.issue("attachment_unavailable", fid, reason=result["unavailable_reason"])
        else:
            state.clear_issue("attachment_unavailable", fid)


def verify_canvas_revision(api, original, before):
    after, _ = resolve_file(api, original)
    if (not is_canvas(after) or metadata_revision(after) != metadata_revision(before)
            or canvas_source(after) != canvas_source(before)):
        raise CanvasRevisionChanged("Slack Canvas changed while downloading; resume to read its current revision")


def probe_video(api, url, progress):
    for attempt in range(6):
        try:
            return video_probe(api.open_file, url)
        except HTTPError as error:
            try:
                delay = file_http_error(error, attempt)
            finally:
                error.close()
        except (URLError, TimeoutError, ConnectionError, OSError, IncompleteRead) as error:
            delay = transient_file_retry(error, attempt)
        progress.pause(delay, attempt=attempt + 1)
    raise RuntimeError("Slack video probe retries exhausted")


def verify_video_revision(api, original, info, proof, part, progress):
    after, url = resolve_file(api, original)
    if (not is_slack_video(after) or metadata_revision(after) != metadata_revision(info)
            or video_source(after) != video_source(info)):
        raise VideoRevisionChanged("Slack video source metadata changed during download")
    if probe_video(api, url, progress) != proof:
        raise VideoRevisionChanged("Slack video rendition changed after download")
    video_prefix(part, proof)


def attachment_record(info, size, digest, properties=None):
    name = info.get("name") or info.get("title") or info["id"]
    result = {"file_id": info["id"], "name": name, "mimetype": info.get("mimetype"),
              "available": True, "bytes": size, "sha256": digest,
              "source_revision": metadata_revision(info), "source_size": info.get("size"),
              "source_updated": info.get("updated") or info.get("edit_timestamp"),
              **(properties or {})}
    filename = safe_name(result["name"])
    kind = result.get("representation", {}).get("kind")
    extension = {"slack_canvas_html": ".html", "slack_video_mp4": ".mp4"}.get(kind)
    if extension and not filename.lower().endswith(extension):
        filename = filename[:160-len(extension)] + extension
    result["path"] = "slack-archive/files/" + info["id"] + "/" + filename
    return result


def video_attachment_result(api, original, info, url, old_result, destination, progress):
    proof = probe_video(api, url, progress)
    if (cached_file(old_result, destination, metadata_revision(info), progress)
            and video_cached(old_result, info, proof)):
        return old_result
    part = Path(str(destination) + ".part")
    verify = lambda: verify_video_revision(api, original, info, proof, part, progress)
    size, digest = transfer(video_opener(api.open_file, proof), url, destination,
                            video_transfer_info(info, proof), progress, before_publish=verify)
    return attachment_record(info, size, digest, video_properties(info, proof))


def attachment_result(api, original, old_result, destination, progress):
    info, url = resolve_file(api, original)
    if is_slack_video(info):
        return video_attachment_result(api, original, info, url, old_result, destination, progress)
    revision = metadata_revision(info)
    canvas = is_canvas(info)
    if (cached_file(old_result, destination, revision, progress)
            and (not canvas or canvas_cached(old_result, info))):
        return old_result
    verify = (lambda: verify_canvas_revision(api, original, info)) if canvas else None
    size, digest = transfer(api.open_file, url, destination, info, progress,
                            before_publish=verify)
    return attachment_record(info, size, digest, canvas_properties(info) if canvas else None)


def collect_files(api, state, progress):
    directory = state.path / "files"
    directory.mkdir(exist_ok=True, mode=0o700)
    rows = state.connection.execute("SELECT id,data,result FROM files ORDER BY id")
    completed = 0
    total = state.count("files")
    for row in rows:
        progress.check()
        original = json.loads(row["data"])
        old_result = json.loads(row["result"]) if row["result"] else None
        destination = directory / (row["id"] + ".bin")
        if destination.is_symlink():
            raise ValueError("attachment cache must not contain symbolic links")
        try:
            result = attachment_result(api, original, old_result, destination, progress)
        except FileUnavailable as error:
            result = {"file_id": row["id"], "name": original.get("name") or row["id"],
                      "mimetype": original.get("mimetype"), "available": False,
                      "unavailable_reason": error.reason,
                      "external_url": original.get("external_url"), "permalink": original.get("permalink")}
        save_file_result(state, row["id"], result)
        completed += 1
        progress.emit("attachments", completed_files=completed, total_files=total,
                      completed=completed, total=total)


def validate_emoji_url(url):
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.hostname not in EMOJI_HOSTS
            or parsed.port not in (None, 443) or parsed.username or parsed.password):
        raise FileUnavailable("unexpected_emoji_asset_host")
    return url


def open_emoji(url, headers=None):
    opener = build_opener(NoRedirect())
    for hop in range(6):
        validate_emoji_url(url)
        request = Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
        try:
            return opener.open(request, timeout=60)
        except HTTPError as error:
            if error.code not in {301, 302, 303, 307, 308}:
                raise
            url = urljoin(url, error.headers.get("Location", ""))
            error.close()
    raise FileUnavailable("emoji_redirect_limit")


def emoji_file_name(name, digest):
    """Unique per emoji: two names that safe_name folds together may share one image."""
    safe = safe_name(name)
    suffix = "" if safe == name else "-" + hashlib.sha256(name.encode()).hexdigest()[:8]
    return safe + suffix + "-" + digest[:12]


def collect_emoji_assets(state, progress):
    catalog = state.get_meta("emoji") or {}
    saved = state.get_meta("emoji_assets") or {}
    directory = state.path / "emoji"
    directory.mkdir(exist_ok=True, mode=0o700)
    for name, source in sorted(catalog.items()):
        progress.check()
        if source.startswith("alias:"):
            saved[name] = {"name": name, "alias": source[6:], "available": True}
            continue
        destination = directory / (hashlib.sha256(name.encode()).hexdigest() + ".bin")
        info = {"id": "emoji:" + name, "source": source}
        revision = metadata_revision(info)
        if cached_file(saved.get(name), destination, revision, progress):
            continue
        try:
            validate_emoji_url(source)
            size, digest = transfer(open_emoji, source, destination, info, progress)
            extension = Path(urlsplit(source).path).suffix
            if extension.lower() not in {".png", ".gif", ".jpg", ".jpeg", ".webp"}:
                extension = ".png"
            saved[name] = {"name": name, "available": True, "bytes": size, "sha256": digest,
                           "path": "slack-archive/emoji/" + emoji_file_name(name, digest) + extension,
                           "source_revision": revision}
            with state.transaction():
                state.clear_issue("custom_emoji_unavailable", name)
        except FileUnavailable as error:
            saved[name] = {"name": name, "available": False, "unavailable_reason": error.reason}
            with state.transaction():
                state.issue("custom_emoji_unavailable", name, reason=error.reason)
        with state.transaction():
            state.set_meta("emoji_assets", saved)
        progress.emit("emoji", completed=len(saved), total=len(catalog))
    with state.transaction():
        state.set_meta("emoji_assets", saved)
