"""Keep navigation in source documents separate from generated Context links."""

from __future__ import annotations

import hashlib
import html
import re
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping
from contextvars import ContextVar
from threading import Lock
from urllib.parse import urlsplit

_DEFINITION = re.compile(
    r"^ {0,3}\[([^\]\r\n]+)\]:[ \t]*(?:\r?\n {0,3})?(<[^<>\r\n]*>|[^\s]+)"
    r"""(?:[ \t]+(?:"(?:\\.|[^"\\\r\n])*"|'(?:\\.|[^'\\\r\n])*'|\((?:\\.|[^)\\\r\n])*\)))?[ \t]*(?=\r?$)""",
    re.MULTILINE,
)
_HTML_TAG = re.compile(r'<!--.*?-->|</?[A-Za-z](?:[^<>"\']|"[^"]*"|\'[^\']*\')*>', re.DOTALL)
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_TARGET_ATTRIBUTES = frozenset({"href", "src", "poster", "action", "data", "xlink:href", "srcset"})
_TAG_NAME = re.compile(r"[A-Za-z][A-Za-z0-9:-]*")
_ATTRIBUTE_NAME = re.compile(r"[^\s=/>]+")


def _html_targets(raw: str) -> list[str]:
    if raw.startswith(("<!--", "</")):
        return []
    name = _TAG_NAME.match(raw, 1)
    if name is None:
        return []
    targets: list[str] = []
    index = name.end()
    length = len(raw)
    while index < length:
        if raw[index].isspace():
            index += 1
            continue
        if raw[index] in "/>":
            break
        attribute = _ATTRIBUTE_NAME.match(raw, index)
        if attribute is None:
            index += 1
            continue
        attribute_name = attribute.group().lower()
        index = attribute.end()
        while index < length and raw[index].isspace():
            index += 1
        if index >= length or raw[index] != "=":
            continue
        index += 1
        while index < length and raw[index].isspace():
            index += 1
        if index < length and raw[index] in "\"'":
            quote = raw[index]
            end = raw.find(quote, index + 1)
            if end == -1:
                value = _substring(raw, index + 1, None)
                index = length
            else:
                value = _substring(raw, index + 1, end)
                index = end + 1
        else:
            end = index
            while end < length and not raw[end].isspace() and raw[end] != ">":
                end += 1
            value = raw[index:end]
            index = end
        if attribute_name in _TARGET_ATTRIBUTES:
            targets.append(value)
    return targets


def _web_target(target: str) -> bool:
    target = html.unescape(target.strip().removeprefix("<").removesuffix(">"))
    target = re.sub(r"\\([!\"#$%&'()*+,\-./:;<=>?@\[\]\\^_`{|}~])", r"\1", target)
    try:
        parsed = urlsplit(target)
        return parsed.scheme.casefold() in {"http", "https"} and bool(parsed.hostname)
    except ValueError:
        return False


def _literal(value: str) -> str:
    escaped = html.escape(value, quote=False)
    for character in "[]`\\*_":
        escaped = escaped.replace(character, f"&#{ord(character)};")
    return escaped


def _label_key(label: str) -> str:
    return " ".join(label.split()).casefold()


def _link_text(label: str, target: str) -> str:
    return f"{_literal(label)}（原文链接：{_literal(target)}）"


def _substring(text: str, start: int, stop: int | None) -> str:
    return text[start:stop]


def _balanced_end(
    text: str,
    start: int,
    opening: str,
    closing: str,
    *,
    literals: Mapping[int, int] | None = None,
    stop: int | None = None,
) -> int:
    depth = 1
    index = start + 1
    stop = len(text) if stop is None else stop
    while index < stop:
        literal_end = literals.get(index) if literals else None
        if literal_end is not None:
            index = literal_end
            continue
        character = text[index]
        if character == "\\":
            index += 2
            continue
        if opening == "(":
            if character == "<":
                end = text.find(">", index + 1, stop)
                if end != -1:
                    index = end + 1
                    continue
            elif character in "\"'" and text[index - 1].isspace():
                end = _quoted_end(text, index, stop)
                if end:
                    index = end
                    continue
        if character == opening:
            depth += 1
        elif character == closing:
            depth -= 1
            if depth == 0:
                return index + 1
        index += 1
    return start


def _quoted_end(text: str, start: int, stop: int) -> int:
    quote = text[start]
    index = start + 1
    while index < stop:
        if text[index] == "\\":
            index += 2
            continue
        if text[index] == quote:
            return index + 1
        index += 1
    return 0


def _title_end(text: str, start: int) -> int:
    character = text[start]
    if character in "\"'":
        return _quoted_end(text, start, len(text))
    if character == "(":
        depth = 1
        index = start + 1
        while index < len(text):
            if text[index] == "\\":
                index += 2
                continue
            if text[index] == "(":
                depth += 1
            elif text[index] == ")":
                depth -= 1
                if depth == 0:
                    return index + 1
            index += 1
    return 0


def _title_suffix_end(text: str) -> int:
    if not text[:1].isspace():
        return 0
    stripped = text.lstrip()
    if not stripped or stripped[0] not in "\"'(":
        return 0
    end = _title_end(stripped, 0)
    if end == 0 or stripped[end:].strip():
        return 0
    return end


def _destination(raw: str) -> str:
    value = raw.strip()
    if not value:
        return ""
    if value.startswith("<"):
        end = value.find(">")
        if end != -1:
            after = _substring(value, end + 1, None)
            if not after.strip() or _title_suffix_end(after):
                return _substring(value, 1, end)
            return value
    index = 0
    depth = 0
    while index < len(value):
        character = value[index]
        if character == "\\":
            index += 2
            continue
        if character == "(":
            depth += 1
        elif character == ")" and depth > 0:
            depth -= 1
        elif character.isspace() and depth == 0:
            break
        index += 1
    destination = value[:index]
    remainder = value[index:]
    if not remainder.strip() or _title_suffix_end(remainder):
        return destination
    return value


def _rewrite_link(
    text: str,
    start: int,
    definitions: dict[str, str],
    render_link: Callable[[str, str], str] | None,
    literals: Mapping[int, int],
) -> tuple[str, int]:
    bracket = start + 1 if text.startswith("![", start) else start
    label_end = _balanced_end(text, bracket, "[", "]", literals=literals)
    if label_end == bracket:
        return text[start], start + 1
    label = _substring(text, bracket + 1, label_end - 1)
    end = label_end
    target = definitions.get(_label_key(label))
    if text.startswith("(", end):
        destination_end = _balanced_end(text, end, "(", ")")
        if destination_end == end:
            return text[start], start + 1
        target = _destination(_substring(text, end + 1, destination_end - 1))
        end = destination_end
    elif text.startswith("[", end):
        reference_end = _balanced_end(text, end, "[", "]", literals=literals)
        if reference_end != end:
            reference = _substring(text, end + 1, reference_end - 1) or label
            target = definitions.get(_label_key(reference))
            end = reference_end
    if target is None:
        return text[start:end], end
    if render_link is not None:
        return render_link(label, target), end
    if _web_target(target):
        # A web link can contain an image whose destination is still local.
        rewritten_label = _rewrite_inline(label, definitions, render_link)
        prefix = _substring(text, start, bracket + 1)
        suffix = _substring(text, label_end - 1, end)
        return prefix + rewritten_label + suffix, end
    return _link_text(label, target), end


def _rewrite_inline(
    text: str,
    definitions: dict[str, str],
    render_link: Callable[[str, str], str] | None = None,
    *,
    literals: Mapping[int, int] | None = None,
    definition_lines: Mapping[int, re.Match[str]] | None = None,
) -> str:
    literals = {start: end for start, end, _ in markdown_protected_ranges(text)} if literals is None else literals
    result: list[str] = []
    index = 0
    while index < len(text):
        definition = definition_lines.get(index) if definition_lines else None
        if definition is not None:
            target = _destination(definition.group(2))
            if render_link is None and _web_target(target):
                result.append(definition.group())
            else:
                result.append(_link_text(definition.group(1), target))
            index = definition.end()
            continue
        literal_end = literals.get(index)
        if literal_end is not None:
            result.append(text[index:literal_end])
            index = literal_end
            continue
        if text[index] == "\\":
            result.append(_substring(text, index, index + 2))
            index += 2
            continue
        if text[index] == "[" or text.startswith("![", index):
            replacement, index = _rewrite_link(text, index, definitions, render_link, literals)
            result.append(replacement)
            continue
        if text[index] == "<":
            autolink = re.match(r"<([^<>\s]+)>", text[index:])
            if autolink is not None and re.match(r"[A-Za-z][A-Za-z0-9+.-]*:", autolink.group(1)):
                target = autolink.group(1)
                result.append(
                    render_link("", target)
                    if render_link
                    else (autolink.group() if _web_target(target) else _link_text("", target))
                )
                index += autolink.end()
                continue
            tag = _HTML_TAG.match(text, index)
            if tag is not None:
                raw = tag.group()
                targets = _html_targets(raw)
                result.append(
                    " ".join(render_link(raw, target) for target in targets)
                    if render_link and targets
                    else (_link_text("", raw) if any(not _web_target(value) for value in targets) else raw)
                )
                index = tag.end()
                continue
            if autolink is not None:
                target = autolink.group(1)
                result.append(
                    render_link("", target)
                    if render_link
                    else (autolink.group() if _web_target(target) else _link_text("", target))
                )
                index += autolink.end()
                continue
        result.append(text[index])
        index += 1
    return "".join(result)


_MARKDOWN_BLOCK_CODE = "block"
_MARKDOWN_INLINE_CODE = "inline"
_MARKDOWN_COMMENT = "comment"


_HTML_COMMENT_TAG_PATTERN: re.Pattern[str] | None = None


def _html_comment_tag_pattern() -> re.Pattern[str]:
    """Return the tag pattern without its string-start anchor, for matches at a position."""

    global _HTML_COMMENT_TAG_PATTERN
    if _HTML_COMMENT_TAG_PATTERN is None:
        from markdown_it.rules_inline.html_inline import HTML_TAG_RE

        pattern = HTML_TAG_RE.pattern
        _HTML_COMMENT_TAG_PATTERN = re.compile(
            pattern[1:] if pattern.startswith("^") else pattern, HTML_TAG_RE.flags,
        )
    return _HTML_COMMENT_TAG_PATTERN


def _html_block_comment_ranges(markdown: str, begin: int, finish: int) -> list[tuple[int, int, str]]:
    """Return the comments one raw HTML block holds, through the end when one stays open."""

    pattern = _html_comment_tag_pattern()
    ranges: list[tuple[int, int, str]] = []
    cursor = begin
    while True:
        index = markdown.find("<!--", cursor, finish)
        if index < 0:
            return ranges
        # A CommonMark comment body never holds "--", so the first "-->" after
        # the opener is the only place the tag can end.
        close = markdown.find("-->", index + 4, finish)
        end = finish if close < 0 else close + 3
        match = pattern.match(markdown, index, end)
        if match is None:
            ranges.append((index, finish, _MARKDOWN_COMMENT))
            return ranges
        ranges.append((index, match.end(), _MARKDOWN_COMMENT))
        cursor = match.end()


_Ranges = list[tuple[int, int, str]]
# Budget in range records, charging even empty results for digest and container overhead.
_RANGE_BUDGET = 131072
_ENTRY_COST = 16
range_cache: ContextVar[Callable[[str], _Ranges] | None] = ContextVar("pcs_markdown_ranges", default=None)


def make_range_cache() -> Callable[[str], _Ranges]:
    """Reuse syntax only. Path, source, alias and graph checks always use current state."""
    entries: OrderedDict[bytes, tuple[tuple[int, int, str], ...]] = OrderedDict()
    size = 0
    lock = Lock()

    def ranges(markdown: str) -> _Ranges:
        nonlocal size
        key = hashlib.sha256(markdown.encode("utf-8", "surrogatepass")).digest()
        with lock:
            if key in entries:
                entries.move_to_end(key)
                return list(entries[key])
        result = _parse_protected_ranges(markdown)
        cost = _ENTRY_COST + len(result)
        if cost <= _RANGE_BUDGET:
            with lock:
                if key not in entries:
                    while size + cost > _RANGE_BUDGET:
                        size -= _ENTRY_COST + len(entries.popitem(last=False)[1])
                    entries[key] = tuple(result)
                    size += cost
        return result

    return ranges


def markdown_protected_ranges(markdown: str) -> list[tuple[int, int, str]]:
    cache = range_cache.get()
    return cache(markdown) if cache is not None else _parse_protected_ranges(markdown)


def _parse_protected_ranges(markdown: str) -> list[tuple[int, int, str]]:
    """Return the raw ranges CommonMark reads as code or as an HTML comment.

    One parse decides both, so a backtick or a fence marker inside a comment
    stays literal, and a comment inside a code example stays literal too.
    """

    from markdown_it import MarkdownIt
    from markdown_it.rules_inline import backtick, html_inline

    if not any(marker in markdown for marker in ("`", "~", "    ", "\t", "<!--")):
        return []
    line_starts = [0]
    line_starts.extend(match.end() for match in re.finditer(r"\r\n?|\n", markdown))
    line_starts.append(len(markdown))
    ranges: list[tuple[int, int, str]] = []
    inline_blocks: list[tuple[int, int]] = []
    base = 0

    def capture(rule, state, silent):
        start = state.pos
        first = len(state.tokens)
        matched = rule(state, silent)
        if matched and not silent:
            for token in state.tokens[first:]:
                if token.type == "code_inline":
                    ranges.append((base + start, base + state.pos, _MARKDOWN_INLINE_CODE))
                    break
                if token.type == "html_inline" and token.content.startswith("<!--"):
                    ranges.append((base + start, base + state.pos, _MARKDOWN_COMMENT))
                    break
        return matched

    parser = MarkdownIt("commonmark", {"html": True})
    blocks = parser.parse(markdown)
    for token in blocks:
        if not token.map:
            continue
        begin, finish = token.map
        start = line_starts[begin]
        end = line_starts[min(finish, len(line_starts) - 1)]
        if token.type in {"fence", "code_block"}:
            ranges.append((start, end, _MARKDOWN_BLOCK_CODE))
        elif token.type == "html_block":
            ranges.extend(_html_block_comment_ranges(markdown, start, end))
        elif token.type == "inline":
            inline_blocks.append((start, end))

    parser.inline.ruler.at("backticks", lambda state, silent: capture(backtick, state, silent))
    parser.inline.ruler.at("html_inline", lambda state, silent: capture(html_inline, state, silent))
    for start, end in inline_blocks:
        base = start
        parser.inline.parse(markdown[start:end], parser, {}, [])

    ranges.sort()
    return ranges


def _blank(text: str) -> str:
    """Hide every character except line breaks, keeping the original offsets."""
    return re.sub(r"[^\r\n]", " ", text)


def managed_markdown_view(markdown: str, is_managed: Callable[[str], bool]) -> str:
    """Hide literal code and ordinary comments without shifting any offsets."""
    parts: list[str] = []
    position = 0
    for start, end, kind in markdown_protected_ranges(markdown):
        token = markdown[start:end]
        parts.append(markdown[position:start])
        parts.append(token if kind == _MARKDOWN_COMMENT and is_managed(token) else _blank(token))
        position = end
    parts.append(markdown[position:])
    return "".join(parts)


def markdown_reference_text(markdown: str) -> str:
    """Return an offset-preserving view of active references."""
    return managed_markdown_view(markdown, lambda _comment: False)


def _rewrite_regions(
    markdown: str,
    transform: Callable[[str], str],
    *,
    select: Callable[[str], bool],
    literal: bool,
) -> str:
    result: list[str] = []
    position = 0
    for start, end, kind in markdown_protected_ranges(markdown):
        if not select(kind):
            continue
        prose, region = markdown[position:start], markdown[start:end]
        result.extend((prose, transform(region)) if literal else (transform(prose), region))
        position = end
    tail = markdown[position:]
    result.append(tail if literal else transform(tail))
    return "".join(result)


def rewrite_reference_prose(markdown: str, transform: Callable[[str], str]) -> str:
    """Rewrite active prose while retaining code and HTML comments unchanged."""
    return _rewrite_regions(markdown, transform, select=lambda _kind: True, literal=False)


def rewrite_markdown_prose(markdown: str, transform: Callable[[str], str]) -> str:
    """Rewrite prose and comments while preserving literal code."""
    return _rewrite_regions(markdown, transform, select=lambda kind: kind != _MARKDOWN_COMMENT, literal=False)


def rewrite_markdown_comments(markdown: str, transform: Callable[[str], str]) -> str:
    """Rewrite complete comments outside code without changing neighboring text."""
    return _rewrite_regions(markdown, transform, select=lambda kind: kind == _MARKDOWN_COMMENT, literal=True)


def _link_segments(markdown: str) -> Iterator[tuple[str, dict[int, int] | None]]:
    """Yield text and inline shields, without breaking links that contain code."""
    position = 0
    literals: dict[int, int] = {}
    for start, end, kind in markdown_protected_ranges(markdown):
        if kind == _MARKDOWN_BLOCK_CODE:
            if position < start:
                yield markdown[position:start], literals
            yield markdown[start:end], None
            position = end
            literals = {}
        else:
            literals[start - position] = end - position
    if position < len(markdown):
        yield markdown[position:], literals


def _active_link_definitions(text: str, literals: Mapping[int, int]) -> Iterator[re.Match[str]]:
    spans = iter(literals.items())
    span = next(spans, None)
    for match in _DEFINITION.finditer(text):
        start = match.start()
        while span is not None and span[1] <= start:
            span = next(spans, None)
        if span is None or start < span[0]:
            yield match


def normalize_source_links(markdown: str, *, render_link: Callable[[str, str], str] | None = None) -> str:
    """Render non-web source destinations as text without following any target.

    Only call this on newly ingested source Markdown, never on generated Context
    or registered source references. The publication validator remains unchanged.
    """
    definitions: dict[str, str] = {}
    segments = []
    for segment, literals in _link_segments(markdown):
        definition_lines = {}
        if literals is not None:
            for match in _active_link_definitions(segment, literals):
                definitions.setdefault(_label_key(match.group(1)), _destination(match.group(2)))
                definition_lines[match.start()] = match
        segments.append((segment, literals, definition_lines))
    return "".join(
        segment if literals is None else _rewrite_inline(
            segment, definitions, render_link, literals=literals, definition_lines=definition_lines
        )
        for segment, literals, definition_lines in segments
    )
