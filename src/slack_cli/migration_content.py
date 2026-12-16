"""Slack message content kept outside `text`: attachments and block-kit blocks.

Archive format 2 keeps only Slack's own `text` in a message's `text` field and
leaves bot output in `slack_raw`. The earlier text export had already flattened
that output into `text` as `Attachment:` lines, and the posts imported from it
carry exactly that shape. Producing it here makes an unchanged source render to
its existing post and gives new posts the same look.

The result is Slack mrkdwn, so `translate` converts it like any other message
text. Anything unrecognized is skipped: a malformed bot payload must never stop
an import.
"""

from __future__ import annotations
import re
from urllib.parse import quote

ATTACHMENT_LABEL = "\nAttachment: "
# The earlier export wrote a button as "<label> button"; existing posts match it.
BUTTON_SUFFIX = " button"
# Slack marks a link preview with any of these keys. The previewed URL is
# already in the message text, so previews show only when nothing else does.
PREVIEW_KEYS = ("from_url", "original_url", "is_app_unfurl", "app_unfurl_url")
# Rich-text elements that are a bare identifier wrapped in Slack markup.
_REFERENCES = {
    "user": ("<@", "user_id", ">"),
    "channel": ("<#", "channel_id", ">"),
    "usergroup": ("<!subteam^", "usergroup_id", ">"),
    "broadcast": ("<!", "range", ">"),
    "emoji": (":", "name", ":"),
}
# A URL without these characters survives translation unchanged as bare text.
_BARE_URL = re.compile(r"[^\s*~<>`\\|\[\]]+")
_STYLES = (("code", "`"), ("bold", "*"), ("italic", "_"), ("strike", "~"))


def _text(value):
    return value if isinstance(value, str) else ""


def _objects(value):
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _object_text(value):
    return _text(value.get("text")) if isinstance(value, dict) else ""


def _present(lines):
    return [line for line in lines if line.strip()]


def _escape(text):
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _angle_url(url):
    return re.sub(r"[\s<>|]", lambda match: quote(match.group(), safe=""), url)


def _styled(text, style):
    if not isinstance(style, dict) or not text.strip():
        return text
    core = text.strip()
    for key, mark in _STYLES:
        if style.get(key) is True:
            core = mark + core + mark
    return text[: len(text) - len(text.lstrip())] + core + text[len(text.rstrip()) :]


def _run(element):
    kind = element.get("type")
    if kind == "text":
        return _styled(_escape(_text(element.get("text"))), element.get("style"))
    if kind == "link":
        url, label = (
            _angle_url(_text(element.get("url"))),
            _escape(_text(element.get("text"))),
        )
        if not url:
            return ""
        return _styled(
            f"<{url}|{label}>" if label else f"<{url}>", element.get("style")
        )
    if kind == "date":
        return _escape(_text(element.get("fallback")))
    if kind in _REFERENCES:
        opening, key, closing = _REFERENCES[kind]
        value = _text(element.get(key))
        return opening + value + closing if value else ""
    return ""


def _runs(elements):
    return "".join(_run(element) for element in _objects(elements))


def _list_items(element):
    indent = element.get("indent")
    padding = "  " * indent if type(indent) is int and indent > 0 else ""
    ordered = element.get("style") == "ordered"
    lines = []
    for number, item in enumerate(_objects(element.get("elements")), 1):
        text = _runs(item.get("elements"))
        if text:
            lines.append(padding + (f"{number}. " if ordered else "\u2022 ") + text)
    return lines


def _rich_text(block):
    lines = []
    for element in _objects(block.get("elements")):
        kind = element.get("type")
        if kind == "rich_text_list":
            lines.extend(_list_items(element))
            continue
        text = _runs(element.get("elements"))
        if not text:
            continue
        if kind == "rich_text_quote":
            text = "\n".join("> " + line for line in text.split("\n"))
        elif kind == "rich_text_preformatted":
            text = "```\n" + text + "\n```"
        elif kind != "rich_text_section":
            continue
        lines.append(text)
    return lines


def _section(block):
    fields = [_object_text(field) for field in _objects(block.get("fields"))]
    return [_object_text(block.get("text")), *fields]


def _header(block):
    return [_object_text(block.get("text"))]


def _context(block):
    return [
        _text(element.get("alt_text"))
        if element.get("type") == "image"
        else _object_text(element)
        for element in _objects(block.get("elements"))
    ]


def _image(block):
    return [_text(block.get("alt_text")) or _object_text(block.get("title"))]


def _actions(block):
    labels = [
        _object_text(element.get("text"))
        for element in _objects(block.get("elements"))
        if element.get("type") == "button"
    ]
    return [label + BUTTON_SUFFIX for label in labels if label]


# Block types without an entry (dividers, tables, carousels) add no text.
_BLOCKS = {
    "section": _section,
    "header": _header,
    "context": _context,
    "image": _image,
    "actions": _actions,
    "rich_text": _rich_text,
}


def _block_lines(blocks):
    lines = []
    for block in _objects(blocks):
        render = _BLOCKS.get(block.get("type"))
        if render is not None:
            lines.extend(render(block))
    return _present(lines)


def _title_link(link):
    # Bare, `*` or `~` pairs in a URL would turn into emphasis; in angle brackets
    # `translate` renders it as one escaped link instead.
    return link if _BARE_URL.fullmatch(link) else "<" + _angle_url(link) + ">"


def _attachment_lines(attachment):
    title, link = _text(attachment.get("title")), _text(attachment.get("title_link"))
    lines = [
        _text(attachment.get("pretext")),
        f"{title} ({_title_link(link)})" if title and link else title,
        _text(attachment.get("text")),
        *_block_lines(attachment.get("blocks")),
    ]
    for field in _objects(attachment.get("fields")):
        name, value = _text(field.get("title")), _text(field.get("value"))
        lines.append(f"{name}: {value}" if name and value else name or value)
    lines.append(_text(attachment.get("footer")))
    return _present(lines) or _present([_text(attachment.get("fallback"))])


def _attachment_chunks(attachments, previews):
    chunks = []
    for attachment in _objects(attachments):
        if any(key in attachment for key in PREVIEW_KEYS) != previews:
            continue
        lines = _attachment_lines(attachment)
        if lines:
            chunks.append(ATTACHMENT_LABEL + "\n".join(lines))
    return chunks


def message_source(row):
    """Slack mrkdwn for one archive row: its text plus any bot content.

    Attachments follow the text. Blocks stand in for text only when the text is
    blank, because they otherwise repeat it. Link previews are the last resort.
    """
    text = row["text"]
    raw = row.get("slack_raw")
    if not isinstance(raw, dict):
        return text
    chunks = _attachment_chunks(raw.get("attachments"), previews=False)
    lead = text
    if not text.strip():
        lead = "\n".join(_block_lines(raw.get("blocks"))) or text
    if not chunks and not lead.strip():
        chunks = _attachment_chunks(raw.get("attachments"), previews=True)
    return lead + "".join(chunks)
