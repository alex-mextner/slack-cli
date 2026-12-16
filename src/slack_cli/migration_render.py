"""Translate Slack mrkdwn; exact source text remains in the private archive."""

from __future__ import annotations
import re
from urllib.parse import quote
from .migration_common import NATIVE_POST_LIMIT, require, native_emoji_name
from .migration_content import message_source

PARAGRAPH_BREAK = re.compile(r"\n[ \t\r]*\n")


def entities(text):
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def label(text):
    return re.sub(r"([\\\[\]])", r"\\\1", text.replace("\n", " "))


def target(url):
    return quote(entities(url), safe="/:#?&=@!$'+,;~%*")


def _angle_end(text, index):
    closing = index + 1
    while closing < len(text) and text[closing] not in "<>\n":
        closing += 1
    return closing + 1 if closing < len(text) and text[closing] == ">" else None


def _code_end(text, index):
    end = index + 1
    while end < len(text) and text[end] == "`":
        end += 1
    marker = text[index:end]
    closing = text.find(marker, end)
    if len(marker) >= 3:
        return (len(text) if closing < 0 else closing + len(marker)), end
    if closing >= 0 and "\n" not in text[end:closing]:
        return closing + len(marker), end
    return None, end


def _source_atom(text, index):
    if text[index] == "<":
        end = _angle_end(text, index)
        return ((index, end, "angle") if end else None), index + 1
    if text[index] == "`":
        end, advance = _code_end(text, index)
        return ((index, end, "code") if end is not None else None), advance
    return None, index + 1


def source_spans(text):
    """Recognize whole Slack tokens before markup inside their labels or URLs."""
    spans, index = [], 0
    while index < len(text):
        if text[index] == "\\":
            index += 2
            continue
        atom, advance = _source_atom(text, index)
        if atom is not None:
            spans.append(atom)
            index = atom[1]
        else:
            index = advance
    return spans


def _quoted_end(text, index, character):
    closing = index + 1
    while closing < len(text) and text[closing] not in "\r\n" + character:
        if text[closing] == "\\":
            if closing + 1 < len(text) and text[closing + 1] in "\r\n":
                break
            closing += 2
        else:
            closing += 1
    return closing + 1 if closing < len(text) and text[closing] == character else None


class _DestinationScan:
    def __init__(self, text, atoms):
        self.text, self.atoms, self.ends, self.stack = text, atoms, {}, []

    def step(self, index):
        text, stack = self.text, self.stack
        atom = self.atoms.get(index)
        if atom is not None:
            if any(c in text[index : atom[1]] for c in "\r\n"):
                stack.clear()
            return atom[1]
        character = text[index]
        if character == "\\":
            if index + 1 < len(text) and text[index + 1] in "\r\n":
                stack.clear()
            return index + 2
        return self.character(index, character)

    def character(self, index, character):
        text, stack = self.text, self.stack
        if character in "\r\n":
            stack.clear()
        elif character in "\"'" and stack and index and text[index - 1].isspace():
            closing = _quoted_end(text, index, character)
            if closing is not None:
                return closing
        elif character == "(":
            stack.append(index)
        elif character == ")" and stack:
            self.ends[stack.pop()] = index + 1
        return index + 1


def destination_ends(text, atoms):
    """Index balanced destinations once; failed links cannot skip later code."""
    scanner, index = _DestinationScan(text, atoms), 0
    while index < len(text):
        index = scanner.step(index)
    return scanner.ends


class _ProtectedScan:
    def __init__(self, text):
        self.text = text
        self.atoms = {span[0]: span for span in source_spans(text)}
        self.destinations = destination_ends(text, self.atoms)
        self.spans, self.brackets = [], []

    def step(self, index):
        text, spans, brackets = self.text, self.spans, self.brackets
        atom = self.atoms.get(index)
        if atom is not None:
            spans.append(atom)
            if "\n" in text[index : atom[1]]:
                brackets.clear()
            return atom[1]
        character = text[index]
        if character == "\\":
            if index + 1 < len(text) and text[index + 1] in "\r\n":
                brackets.clear()
            return index + 2
        return self.character(index, character)

    def character(self, index, character):
        if character == "\n" and PARAGRAPH_BREAK.match(self.text, index):
            self.brackets.clear()
        elif character == "[":
            self.brackets.append(index)
        elif character == "]" and self.brackets:
            return self.closing_bracket(index)
        return index + 1

    def closing_bracket(self, index):
        start = self.brackets.pop()
        end = self.destinations.get(index + 1)
        if end is None:
            return index + 1
        while self.spans and self.spans[-1][0] >= start:
            self.spans.pop()
        self.spans.append((start, end, "link"))
        return end


def protected_spans(text):
    """Find code, Slack tokens and inline links with bounded linear scanning."""
    scanner, index = _ProtectedScan(text), 0
    while index < len(text):
        index = scanner.step(index)
    return scanner.spans


def private_references(text, channels):
    """Remove Slack-generated private labels even inside native link labels."""
    pieces, cursor = [], 0
    for start, end, kind in source_spans(text):
        raw = text[start:end]
        if kind != "angle" or not raw.startswith("<#"):
            continue
        reference = raw[2:-1].partition("|")[0]
        channel = channels.get(reference)
        if channel and channel["kind"] == "channel" and channel["type"] == "O":
            continue
        pieces.extend(
            (
                text[cursor:start],
                "private Slack channel" if channel else "Slack channel",
            )
        )
        cursor = end
    pieces.append(text[cursor:])
    return "".join(pieces)


def _channel_value(link, separator, title, channels):
    channel = channels.get(link[1:])
    if channel and channel["kind"] == "channel" and channel["type"] == "O":
        visible = entities(title) if separator else channel["display_name"]
        return f"[{label(visible)}](/{channel['team']}/channels/{channel['name']})"
    return "private Slack channel" if channel else "Slack channel"


def _angle_value(raw, users, channels):
    link, separator, title = raw[1:-1].partition("|")
    if re.match(r"^(?:https?://|mailto:)", link, re.I):
        visible = entities(title) if separator else entities(link)
        return f"[{label(visible)}]({target(link)})"
    if link.startswith("@"):
        name = users.get(link[1:], {}).get("username")
        return "@" + name if name else entities(raw)
    if link.startswith("#"):
        return _channel_value(link, separator, title, channels)
    if link in ("!here", "!channel", "!everyone"):
        return "@" + link[1:]
    if separator and link.startswith(("!subteam^", "!date^")):
        return entities(title)
    return raw.replace("<", "&lt;").replace(">", "&gt;")


def translate(text, users, channels):
    require(isinstance(text, str), "message_text_not_string")
    prefix = "\x01CHATAPP_TOKEN_"
    require(prefix not in text, "reserved_render_token_in_source")
    protected = []

    def hold(value):
        protected.append(value)
        return f"{prefix}{len(protected) - 1}\x02"

    def angle(raw):
        return hold(_angle_value(raw, users, channels))

    def plain(value):
        parts, start, index = [], 0, 0
        while index < len(value):
            if value[index] != "<":
                index += 1
                continue
            closing = index + 1
            while closing < len(value) and value[closing] not in "<>\n":
                closing += 1
            if closing < len(value) and value[closing] == ">":
                parts.extend((value[start:index], angle(value[index : closing + 1])))
                start = closing + 1
                index = start
            else:
                index = closing
        parts.append(value[start:])
        return "".join(parts)

    pieces, cursor = [], 0
    for start, end, kind in protected_spans(text):
        pieces.append(plain(text[cursor:start]))
        if kind == "angle":
            pieces.append(angle(text[start:end]))
        else:
            value = (
                entities(text[start:end])
                if kind == "code"
                else private_references(text[start:end], channels)
            )
            pieces.append(hold(value))
        cursor = end
    pieces.append(plain(text[cursor:]))
    rendered = entities("".join(pieces))
    rendered = re.sub(
        r"(?<![\\*])\*(?![\s*])([^*\n]+?)(?<!\s)\*(?!\*)", r"**\1**", rendered
    )
    rendered = re.sub(
        r"(?<![\\~])~(?![\s~])([^~\n]+?)(?<!\s)~(?!~)", r"~~\1~~", rendered
    )
    return re.sub(
        re.escape(prefix) + r"(\d+)\x02",
        lambda match: protected[int(match.group(1))],
        rendered,
    )


def reaction_footer(reactions):
    if not reactions:
        return ""
    observed = {}
    for reaction in reactions:
        require(isinstance(reaction, dict), "invalid_reaction_observation")
        name, count = reaction.get("name"), reaction.get("count")
        native_emoji_name(name)
        require(type(count) is int and count > 0, "invalid_reaction_count")
        observed.setdefault(name, set()).add(count)
    pieces = []
    for name, counts in sorted(observed.items()):
        amount = " / ".join("×" + str(count) for count in sorted(counts))
        pieces.append(f":{native_emoji_name(name)}: {amount}")
    return "\n\n_Reactions from Slack:_ " + " · ".join(pieces)


def file_footer(files):
    """Stable across later binary recovery: availability never affects post text."""
    if not files:
        return ""
    lines = ["", "", "_Files from Slack:_"]
    for item in files:
        name = str(item.get("name") or "Attached file").replace("\n", " ")
        lines.append(f"- {label(name)}")
    return "\n".join(lines)


def _open_fence(body):
    """Marker of the code fence still open at the end of `body`, if any."""
    fence = None
    for line in body.splitlines():
        match = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if match is None:
            continue
        marker, trailing = match.groups()
        if fence is None:
            fence = marker
        elif (
            marker[0] == fence[0] and len(marker) >= len(fence) and not trailing.strip()
        ):
            fence = None
    return fence


def history_body(body, reactions, files):
    footer = reaction_footer(reactions) + file_footer(files)
    fence = _open_fence(body)
    closed = bool(fence and footer)
    if closed:
        body = body.rstrip("\n") + "\n" + fence
    empty = not body and not footer
    if empty:
        body = "[Empty message in Slack archive]"
    return body + footer, closed, empty


def _emoji_plain(text, aliases):
    pattern = re.compile(r"(?<![\\\w]):([A-Za-z0-9_+\-]+):")
    return pattern.sub(
        lambda match: ":" + aliases.get(match.group(1), match.group(1)) + ":", text
    )


def _emoji_link(text, aliases):
    atoms = {span[0]: span for span in source_spans(text)}
    opening = next(
        (
            start
            for start, end in destination_ends(text, atoms).items()
            if end == len(text) and start > 0 and text[start - 1] == "]"
        ),
        None,
    )
    if opening is None:
        return text
    label = text[1 : opening - 1]
    pieces, cursor = [], 0
    for start, end, kind in source_spans(label):
        pieces.extend((_emoji_plain(label[cursor:start], aliases), label[start:end]))
        cursor = end
    pieces.append(_emoji_plain(label[cursor:], aliases))
    return text[0] + "".join(pieces) + text[opening - 1 :]


def translate_emoji_tokens(text, aliases):
    """Replace visible custom emoji tokens without changing code or link targets."""
    if not aliases:
        return text
    pieces, cursor = [], 0
    for start, end, kind in protected_spans(text):
        value = (
            _emoji_link(text[start:end], aliases) if kind == "link" else text[start:end]
        )
        pieces.extend((_emoji_plain(text[cursor:start], aliases), value))
        cursor = end
    pieces.append(_emoji_plain(text[cursor:], aliases))
    return "".join(pieces)


# Follows attachment or block content that was cut to fit NATIVE_POST_LIMIT.
TRUNCATION_NOTICE = (
    "\n\n_[Truncated to fit the Mattermost post size limit: {} characters "
    "of Slack content omitted.]_"
)
# A cut ends at the last line break, else the last space, within this many
# characters of the end; with neither it ends mid-word.
CUT_REACH = 1000


def _common_length(first, second):
    index = 0
    for left, right in zip(first, second):
        if left != right:
            break
        index += 1
    return index


def _cut_point(added):
    window = max(0, len(added) - CUT_REACH)
    for separator in ("\n", " "):
        index = added.rfind(separator, window)
        if index > 0:
            return index
    return len(added)


def _shortened(body, floor, cut):
    """`body` up to `cut` (never before `floor`), ended cleanly, then the notice; and how much that omits."""
    stop = floor + _cut_point(body[floor:cut])
    kept = body[:stop]
    fence = _open_fence(kept)
    if fence:
        kept = kept.rstrip("\n") + "\n" + fence
    return kept + TRUNCATION_NOTICE.format(len(body) - stop), len(body) - stop


def _hard_cut(result, limit):
    """The footers alone leave no room for the notice, so the finished message itself is cut at the limit."""
    message, closed, empty = result
    room = limit - len(TRUNCATION_NOTICE.format(len(message)))
    if room < 0:
        return (*result, 0)
    return (message[:room] + TRUNCATION_NOTICE.format(len(message) - room), closed, empty, len(message) - room)


def render_post(row, users, channels, aliases=None, limit=NATIVE_POST_LIMIT):
    """Render an archive row as its native post: `(message, closed, empty, omitted)`.

    Slack's text, then attachment and block content, then the reaction and file footers, in at
    most `limit` characters. What does not fit is cut at a line or word boundary and followed by
    a notice that says how much, and `omitted` is that many characters of Slack content (0 when
    nothing was cut). The added content goes first, so the message's own text stays whole while it
    fits; a text that is too long by itself is cut too, and the footers stay whole. When not even
    the notice fits beside what must stay, the added content is left out without one. When the
    footers alone leave no room for the notice, the finished message is cut at the limit. Only a
    limit too small to hold the notice returns a body over it, for the caller's size check to refuse.
    """
    reactions, files = row.get("reactions", []), row.get("files", [])

    def finish(body):
        message, closed, empty = history_body(body, reactions, files)
        return translate_emoji_tokens(message, aliases or {}), closed, empty

    source = message_source(row)
    body = translate(source, users, channels)
    result = finish(body)
    if len(result[0]) <= limit:
        return (*result, 0)
    # The rendered message text is what `floor` protects from any cut, as long as it fits alone.
    own = translate(row["text"], users, channels)
    own_fits = len(finish(own)[0]) <= limit
    floor = _common_length(own, body) if own_fits else 0

    def cut_at(cut):
        shortened, omitted = _shortened(body, floor, cut)
        return (*finish(shortened), omitted)

    if len(cut_at(floor)[0]) > limit:
        return (*finish(own), len(body) - floor) if own_fits else _hard_cut(result, limit)
    # Nothing cut beyond the limit can fit, so the search never reads far into
    # huge content. `low` fits; `high` is taken not to.
    low, high = floor, min(len(body), limit + 1)
    while high - low > 1:
        middle = (low + high) // 2
        if len(cut_at(middle)[0]) <= limit:
            low = middle
        else:
            high = middle
    return cut_at(low)


def render_history(row, users, channels, aliases=None, limit=NATIVE_POST_LIMIT):
    """`render_post` without the count of what was cut: `(message, closed, empty)`."""
    return render_post(row, users, channels, aliases, limit)[:3]
