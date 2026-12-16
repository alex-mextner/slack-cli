"""Strict HTML representation handling for downloadable Slack canvases."""
from __future__ import annotations

import codecs
from html.parser import HTMLParser

SOURCE_FIELDS = ("id", "name", "title", "mimetype", "filetype", "mode", "size",
                 "created", "updated", "edit_timestamp")
VOID_TAGS = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input",
                       "link", "meta", "param", "source", "track", "wbr"})
REJECTED_TAGS = frozenset({"script", "form", "input", "button", "iframe", "frame",
                          "frameset", "object", "embed"})


class CanvasRevisionChanged(RuntimeError):
    """A new attempt must re-read metadata before downloading this canvas."""


def is_canvas(info):
    return (info.get("mode") == "quip" and info.get("filetype") == "quip"
            and info.get("mimetype") == "application/vnd.slack-docs"
            and info.get("is_external") is not True)


def canvas_source(info):
    return {key: info[key] for key in SOURCE_FIELDS if key in info}


def canvas_properties(info):
    name = str(info.get("name") or info.get("title") or info["id"])
    if not name.lower().endswith(".html"):
        name += ".html"
    return {"name": name, "mimetype": "text/html", "source_metadata": canvas_source(info),
            "representation": {
                "kind": "slack_canvas_html",
                "source": "url_private_download" if info.get("url_private_download") else "url_private",
                "content_type": "text/html", "transport_complete": True,
                "source_revision_verified": True,
                "limitations": [
                    "HTML preserves external resource references; external assets are not fetched.",
                    "This is Slack's rendered HTML representation, not its internal Canvas document.",
                ],
            }}


def canvas_cached(result, info):
    provenance = (result or {}).get("representation") or {}
    return (provenance.get("kind") == "slack_canvas_html"
            and provenance.get("transport_complete") is True
            and provenance.get("source_revision_verified") is True
            and result.get("source_metadata") == canvas_source(info)
            and result.get("mimetype") == "text/html")


def canvas_length(response):
    headers = response.headers
    content_type = headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
    if response.getcode() != 200 or content_type != "text/html":
        raise RuntimeError("Slack Canvas download did not return an HTML document")
    if headers.get("Content-Encoding", "identity").strip().lower() != "identity":
        raise RuntimeError("Slack Canvas download uses an unsupported content encoding")
    length, transfer = headers.get("Content-Length"), headers.get("Transfer-Encoding")
    if transfer:
        if transfer.strip().lower() != "chunked" or length is not None:
            raise RuntimeError("Slack Canvas response has ambiguous HTTP framing")
        if getattr(response, "chunked", None) is not True:
            raise RuntimeError("Slack Canvas chunk framing is not verified by the HTTP reader")
        return None
    if length is None or not length.isdecimal():
        raise RuntimeError("Slack Canvas response has no verifiable HTTP length")
    return int(length)


class CanvasHTML(HTMLParser):
    """Check the Slack renderer envelope without rewriting the archived bytes."""

    def __init__(self, response):
        super().__init__(convert_charrefs=True)
        self.expected = canvas_length(response)
        self.decoder = codecs.getincrementaldecoder("utf-8")("strict")
        self.stack = []
        self.root_seen = False
        self.root_closed = False

    def handle_starttag(self, tag, attrs):
        if tag in REJECTED_TAGS:
            raise RuntimeError("Slack Canvas response contains an unexpected interactive page")
        if not self.stack:
            classes = dict(attrs).get("class", "").split()
            if self.root_seen or tag != "div" or "quip-canvas-content" not in classes:
                raise RuntimeError("Slack Canvas response is missing its renderer envelope")
            self.root_seen = True
        if tag not in VOID_TAGS:
            self.stack.append(tag)

    def handle_endtag(self, tag):
        # Slack emits explicit closing tags for HTML void elements such as img/br.
        if tag in VOID_TAGS and self.stack:
            return
        if not self.stack or self.stack[-1] != tag:
            raise RuntimeError("Slack Canvas HTML structure is incomplete or inconsistent")
        self.stack.pop()
        if not self.stack:
            self.root_closed = True

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID_TAGS:
            self.handle_endtag(tag)

    def handle_data(self, data):
        if not self.stack and data.strip():
            raise RuntimeError("Slack Canvas response has data outside its renderer envelope")

    def feed_bytes(self, data, *, final=False):
        try:
            self.feed(self.decoder.decode(data, final=final))
        except UnicodeError:
            raise RuntimeError("Slack Canvas HTML is not complete UTF-8") from None

    def finish(self, response, received):
        self.feed_bytes(b"", final=True)
        self.close()
        if not self.root_seen or not self.root_closed or self.stack or self.rawdata:
            raise RuntimeError("Slack Canvas HTML ended before its renderer envelope closed")
        if self.expected is not None and received != self.expected:
            raise RuntimeError("attachment response ended before its declared length")
        if not response.isclosed():
            raise RuntimeError("Slack Canvas HTTP framing has not finished")
