"""Version-bound MP4 renditions returned for Slack's native video clips."""
from __future__ import annotations

import hashlib
import re

SOURCE_FIELDS = ("id", "name", "title", "mode", "filetype", "mimetype", "subtype",
                 "size", "created", "updated", "edit_timestamp", "duration_ms",
                 "is_external", "is_modified_by_ai")


class VideoRevisionChanged(RuntimeError):
    """A subsequent attempt must obtain fresh source metadata and rendition proof."""


def is_slack_video(info):
    return (info.get("mode") == "hosted" and info.get("filetype") == "mp4"
            and info.get("mimetype") == "video/mp4"
            and info.get("subtype") == "slack_video"
            and info.get("is_external") is False)


def video_source(info):
    return {key: info[key] for key in SOURCE_FIELDS if key in info}


def video_headers(response):
    headers = response.headers
    if headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "video/mp4":
        raise RuntimeError("Slack video rendition did not return video/mp4")
    if headers.get("Content-Encoding", "identity").lower() != "identity" or headers.get("Transfer-Encoding"):
        raise RuntimeError("Slack video rendition has unsupported transfer framing")
    length, etag = headers.get("Content-Length", ""), headers.get("ETag", "")
    if not length.isdecimal() or not re.fullmatch(r'"[\x21\x23-\x7e]{1,255}"', etag):
        raise RuntimeError("Slack video rendition requires a length and strong ETag")
    return int(length), etag


def video_range(response):
    match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("Content-Range", ""))
    if not match:
        raise RuntimeError("Slack video rendition has an invalid Content-Range")
    start, end, total = map(int, match.groups())
    if start > end or end >= total:
        raise RuntimeError("Slack video rendition has inconsistent range boundaries")
    return start, end, total


def video_probe(opener, url):
    with opener(url, headers={"Range": "bytes=0-31"}) as response:
        length, etag = video_headers(response)
        if response.getcode() != 206:
            raise RuntimeError("Slack video rendition did not supply a bounded range probe")
        start, end, total = video_range(response)
        if (start, end, length) != (0, 31, 32) or total <= 32:
            raise RuntimeError("Slack video rendition range probe is incomplete")
        prefix = response.read(33)
        if len(prefix) != 32 or not response.isclosed():
            raise RuntimeError("Slack video rendition probe ended before its declared length")
    first_box = int.from_bytes(prefix[:4], "big")
    if prefix[4:8] != b"ftyp" or not 16 <= first_box <= total:
        raise RuntimeError("Slack video rendition is not an MP4 resource")
    return {"http_total_bytes": total, "etag": etag,
            "prefix_sha256": hashlib.sha256(prefix).hexdigest()}


def validate_video_response(response, proof, offset):
    length, etag = video_headers(response)
    if etag != proof["etag"]:
        raise VideoRevisionChanged("Slack video rendition changed during download")
    total = proof["http_total_bytes"]
    if response.getcode() == 200:
        if length != total or response.headers.get("Content-Range"):
            raise RuntimeError("Slack video rendition length differs from its verified resource")
        return
    if response.getcode() != 206:
        raise RuntimeError("Slack video rendition returned an unexpected HTTP status")
    if video_range(response) != (offset, total - 1, total) or length != total - offset:
        raise RuntimeError("Slack video rendition response does not cover its verified range")


def video_opener(opener, proof):
    def open_file(url, headers=None):
        headers = headers or {}
        selected = headers.get("Range")
        match = re.fullmatch(r"bytes=(\d+)-", selected) if selected else None
        if selected and (not match or headers.get("If-Range") != proof["etag"]):
            raise RuntimeError("Slack video resume is not bound to its verified ETag")
        offset = int(match[1]) if match else 0
        response = opener(url, headers=headers)
        try:
            validate_video_response(response, proof, offset)
        except BaseException:
            response.close()
            raise
        return response
    return open_file


def video_transfer_info(info, proof):
    return {**info, "size": proof["http_total_bytes"],
            "source": "slack_video_mp4:" + proof["etag"]}


def video_prefix(path, proof):
    with path.open("rb") as stream:
        prefix = stream.read(32)
    if (path.stat().st_size != proof["http_total_bytes"]
            or hashlib.sha256(prefix).hexdigest() != proof["prefix_sha256"]):
        raise RuntimeError("Slack video bytes differ from the verified rendition")


def video_properties(info, proof):
    name = str(info.get("name") or info.get("title") or info["id"])
    if not name.lower().endswith(".mp4"):
        name += ".mp4"
    return {"name": name, "mimetype": "video/mp4", "source_metadata": video_source(info),
            "representation": {
                "kind": "slack_video_mp4",
                "source": "url_private_download" if info.get("url_private_download") else "url_private",
                **proof, "transport_complete": True, "source_revision_verified": True,
                "limitations": [
                    "These are Slack's provided MP4 rendition bytes; original-upload bytes may differ.",
                ],
            }}


def video_cached(result, info, proof):
    provenance = (result or {}).get("representation") or {}
    return (provenance.get("kind") == "slack_video_mp4"
            and provenance.get("transport_complete") is True
            and provenance.get("source_revision_verified") is True
            and result.get("source_metadata") == video_source(info)
            and all(provenance.get(key) == value for key, value in proof.items()))
