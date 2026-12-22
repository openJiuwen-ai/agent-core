# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bounded local document conversion and its short-lived parser worker.

The worker is executed as a file to avoid importing the agent runtime. It reads
the original document and returns Markdown through a pipe, without a disk copy.
"""

from __future__ import annotations

import contextlib
import base64
import csv
import hashlib
import html
import io
import json
import os
import posixpath
import re
import subprocess
import sys
import threading
import time
import zipfile
from collections.abc import Callable, Iterable
from concurrent.futures import Future
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urljoin

_SUBTITLE_EXTENSIONS = frozenset({".srt", ".vtt", ".ass", ".ssa", ".lrc"})
OFFICE_EXTENSIONS = frozenset({
    ".docm", ".dotx", ".dotm",
    ".pptx", ".pptm", ".potx", ".potm", ".ppsx", ".ppsm", ".sldx", ".sldm", ".ppam",
    ".xls", ".xlsx", ".xlsm", ".xlsb", ".xlt", ".xltx", ".xltm", ".xla", ".xlam", ".xlw",
    ".odt", ".ott", ".ods", ".ots", ".odp", ".otp",
})
EXTENSIONS = frozenset({".html", ".htm", ".csv", ".tsv"}) | OFFICE_EXTENSIONS | _SUBTITLE_EXTENSIONS
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_ROWS = 10_000
MAX_COLUMNS = 256
MAX_SLIDES = 1_000
CONVERSION_SECONDS = 3.0
_PARSER_STARTS = threading.BoundedSemaphore(32)


def _close_parser(process: subprocess.Popen) -> None:
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        if process.poll() is None:
            process.kill()
        process.wait(timeout=0.5)
    if process.stdout is not None:
        with contextlib.suppress(OSError):
            process.stdout.close()


def _discard_parser(launch: Future) -> None:
    with contextlib.suppress(Exception):
        _close_parser(launch.result())


def convert_document(
    path: Path, extension: str, *, max_chars: int, cancelled: Callable[[], bool],
) -> dict[str, object]:
    """Convert off the event loop and terminate parsing on timeout/cancellation."""
    if cancelled():
        raise ValueError("local document conversion cancelled")
    deadline = time.monotonic() + CONVERSION_SECONDS
    if not _PARSER_STARTS.acquire(blocking=False):
        raise ValueError("local document parser creation is busy")
    launch = Future()
    process = None

    def spawn():
        try:
            try:
                created = subprocess.Popen(
                    [str(Path(sys.base_prefix) / "python.exe") if os.name == "nt" else sys.executable,
                     str(Path(__file__)), extension, str(path), str(max_chars), json.dumps(sys.path)],
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
            finally:
                # Release before waking the normal executor's waiter. Only OS
                # creation uses a slot, not parsing or late-handle cleanup.
                _PARSER_STARTS.release()
        except Exception as exc:
            launch.set_exception(exc)
        else:
            launch.set_result(created)

    try:
        threading.Thread(target=spawn, name="pcs-parser-start", daemon=True).start()
    except Exception:
        _PARSER_STARTS.release()
        raise
    try:
        # An OS creation call can outlast cancellation. Its owned daemon takes
        # care of any late handle without occupying the shared tool executor.
        while process is None:
            if cancelled() or time.monotonic() >= deadline:
                raise ValueError("local document conversion cancelled or timed out")
            try:
                process = launch.result(timeout=0.02)
            except TimeoutError:
                if launch.done():
                    process = launch.result()
        while True:
            if cancelled() or time.monotonic() >= deadline:
                raise ValueError("local document conversion cancelled or timed out")
            try:
                output, _ = process.communicate(timeout=0.02)
                break
            except subprocess.TimeoutExpired:
                pass
        result = json.loads(output)
        if process.returncode or not isinstance(result, dict) or not isinstance(result.get("content"), str):
            raise ValueError("local document conversion failed")
        return result
    finally:
        if process is None:
            launch.add_done_callback(_discard_parser)
        else:
            _close_parser(process)


def _text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)


def _cell(value: object) -> str:
    return (
        _text(value).replace("\\", "\\\\").replace("|", "\\|")
        .replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br>")
    )


def _column(index: int) -> str:
    label = ""
    while index:
        index, remainder = divmod(index - 1, 26)
        label = chr(65 + remainder) + label
    return label


def _table(rows: Iterable[tuple[int, list[object]]], *, max_chars: int) -> tuple[str, bool]:
    """Keep source record numbers and bound sparse/wide tables before rendering."""
    parts: list[str] = []
    chunk: list[tuple[int, list[str]]] = []
    size = 0
    truncated = False

    def flush() -> None:
        if not chunk:
            return
        width = max(len(values) for _, values in chunk)
        parts.append(f"\nRows {chunk[0][0]}–{chunk[-1][0]}\n\n")
        parts.append("| Row | " + " | ".join(_column(index + 1) for index in range(width)) + " |\n")
        parts.append("| --- | " + " | ".join("---" for _ in range(width)) + " |\n")
        for number, values in chunk:
            parts.append(f"| {number} | " + " | ".join(values + [""] * (width - len(values))) + " |\n")
        chunk.clear()

    for count, (number, values) in enumerate(rows):
        if count >= MAX_ROWS:
            truncated = True
            break
        if len(values) > MAX_COLUMNS:
            truncated = True
        values = values[:MAX_COLUMNS]
        while values and values[-1] is None:
            values.pop()
        cells = [_cell(value) for value in values]
        if not any(cells):
            continue
        size += sum(len(value) for value in cells) + 4 * len(cells) + 32
        chunk.append((number, cells))
        if size >= max_chars:
            truncated = True
            break
        if len(chunk) == 100:
            flush()
    flush()
    text = "".join(parts)
    return text[:max_chars], truncated or len(text) > max_chars


def _decode(raw: bytes) -> str:
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("gb18030")


def _html(raw: bytes, origin: str) -> tuple[str, bool]:
    from bs4 import BeautifulSoup
    from markdownify import markdownify

    soup = BeautifulSoup(raw, "html.parser")
    for tag in soup(["script", "style", "noscript", "template", "nav", "form", "button"]):
        tag.decompose()
    root = soup.find("article") or soup.find("main") or soup.body or soup
    for tag in root.find_all(["a", "img"]):
        attribute = "href" if tag.name == "a" else "src"
        value = str(tag.get(attribute, ""))
        if value.startswith("data:"):
            tag.replace_with(tag.get("alt", ""))
        elif value:
            tag[attribute] = urljoin(origin, value)
    try:
        return markdownify(str(root), heading_style="ATX", bullets="-", code_language=""), False
    except Exception:
        return root.get_text("\n", strip=True), True


def _check_archive(raw: bytes) -> None:
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        if sum(info.file_size for info in archive.infolist()) > MAX_ARCHIVE_BYTES:
            raise ValueError("decompressed document archive exceeds limit")


def _xlsx(raw: bytes, max_chars: int) -> tuple[str, bool]:
    from openpyxl import load_workbook

    _check_archive(raw)
    book = load_workbook(io.BytesIO(raw), read_only=True, data_only=False, keep_links=False)
    parts: list[str] = []
    size = 0
    truncated = False

    def rows(worksheet):
        records = worksheet.iter_rows(
            max_row=min(worksheet.max_row or MAX_ROWS + 1, MAX_ROWS + 1),
            max_col=min(worksheet.max_column or MAX_COLUMNS, MAX_COLUMNS + 1),
        )
        for number, row in enumerate(records, 1):
            yield number, [cell.value for cell in row]

    try:
        for sheet in book:
            text, limited = _table(rows(sheet), max_chars=max_chars - size)
            if text:
                text = f"\n## Sheet {sheet.title}\n" + text
                parts.append(text)
                size += len(text)
            truncated |= limited or (sheet.max_row or 0) > MAX_ROWS or (sheet.max_column or 0) > MAX_COLUMNS
            if size >= max_chars:
                truncated = True
                break
    finally:
        book.close()
    return "".join(parts), truncated


def _xls(raw: bytes, max_chars: int) -> tuple[str, bool]:
    import xlrd

    book = xlrd.open_workbook(file_contents=raw, on_demand=True, logfile=io.StringIO())
    parts: list[str] = []
    size = 0
    truncated = False

    def rows(worksheet):
        for index in range(min(worksheet.nrows, MAX_ROWS + 1)):
            values = []
            for cell in worksheet.row(index)[:MAX_COLUMNS + 1]:
                value = cell.value
                if cell.ctype == xlrd.XL_CELL_DATE:
                    value = xlrd.xldate_as_datetime(value, book.datemode)
                values.append(value)
            yield index + 1, values

    try:
        for sheet in book.sheets():
            text, limited = _table(rows(sheet), max_chars=max_chars - size)
            if text:
                text = f"\n## Sheet {sheet.name}\n" + text
                parts.append(text)
                size += len(text)
            truncated |= limited or sheet.nrows > MAX_ROWS or sheet.ncols > MAX_COLUMNS
            if size >= max_chars:
                truncated = True
                break
    finally:
        book.release_resources()
    return "".join(parts), truncated


def _pptx(raw: bytes, max_chars: int) -> tuple[str, bool]:
    from pptx import Presentation

    _check_archive(raw)
    presentation = Presentation(io.BytesIO(raw))
    parts: list[str] = []
    size = 0
    truncated = len(presentation.slides) > MAX_SLIDES

    def shapes_text(shapes):
        nonlocal truncated
        for shape in shapes:
            if shape.shape_type == 6:  # MSO_SHAPE_TYPE.GROUP
                yield from shapes_text(shape.shapes)
            elif shape.has_table:
                text, limited = _table(
                    ((index + 1, [cell.text for cell in row.cells]) for index, row in enumerate(shape.table.rows)),
                    max_chars=max_chars,
                )
                truncated |= limited
                yield text
            elif shape.has_text_frame:
                for paragraph in shape.text_frame.paragraphs:
                    if paragraph.text.strip():
                        yield "  " * min(paragraph.level, 8) + "- " + paragraph.text

    for index, slide in enumerate(presentation.slides):
        if index >= MAX_SLIDES:
            break
        texts: list[str] = []
        for text in shapes_text(slide.shapes):
            if text:
                texts.append(text)
                size += len(text) + 2
            if size >= max_chars:
                truncated = True
                break
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame is not None:
            notes = slide.notes_slide.notes_text_frame.text.strip()
            if notes:
                texts.append("### Notes\n\n" + notes)
                size += len(notes) + 12
        if texts:
            text = f"\n## Slide {index + 1}\n\n" + "\n\n".join(texts)
            parts.append(text)
            size += len(f"\n## Slide {index + 1}\n\n")
        if size >= max_chars:
            truncated = True
            break
    return "".join(parts), truncated


def _clean_markdown(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    lines: list[str] = []
    fence: str | None = None
    blanks = 0
    for line in text.split("\n"):
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if marker:
            value = marker[1]
            if fence is None:
                fence = value
            elif value[0] == fence[0] and len(value) >= len(fence):
                fence = None
        if fence is None and not line.strip():
            blanks += 1
            if blanks > 1:
                continue
        else:
            blanks = 0
        lines.append(line)
    return "\n".join(lines).strip()


def _word(raw: bytes, max_chars: int) -> tuple[str, bool]:
    from docx import Document
    from docx.table import Table

    document = Document(io.BytesIO(_office_package(raw, presentation=False, word=True)))
    parts: list[str] = []
    size = 0
    for block in document.iter_inner_content():
        if isinstance(block, Table):
            texts = (" | ".join(cell.text.replace("\n", " ") for cell in row.cells) for row in block.rows)
        else:
            texts = (block.text,)
        for text in texts:
            if not text:
                continue
            if parts:
                text = "\n\n" + text
            parts.append(text[:max(0, max_chars - size)])
            size += len(text)
            if size >= max_chars:
                return "".join(parts), True
    return "".join(parts), False


def _xlsb(raw: bytes, max_chars: int) -> tuple[str, bool]:
    from pyxlsb import open_workbook

    _check_archive(raw)
    parts: list[str] = []
    size = 0
    truncated = False
    with open_workbook(io.BytesIO(raw)) as book:
        for number, name in enumerate(book.sheets, 1):
            with book.get_sheet(number) as sheet:
                if sheet.dimension is None:
                    continue
                if sheet.dimension.c + sheet.dimension.w > 16_384 or sheet.dimension.r + sheet.dimension.h > 1_048_576:
                    raise ValueError("invalid XLSB worksheet dimensions")
                text, limited = _table(
                    ((row[0].r + 1, [cell.v for cell in row[:MAX_COLUMNS + 1]])
                     for row in sheet.rows(sparse=True) if row), max_chars=max_chars - size,
                )
                text = f"\n## Sheet {name}\n" + text
                parts.append(text)
                size += len(text)
                truncated |= limited
                if size >= max_chars:
                    truncated = True
                    break
    return "".join(parts), truncated


def _office_package(raw: bytes, *, presentation: bool, single_slide: bool = False, word: bool = False) -> bytes:
    """Adapt an in-memory OOXML main part for the existing read-only parsers."""
    from lxml import etree

    _check_archive(raw)
    content_type = ("application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"
                    if presentation else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml")
    main = "ppt/presentation.xml" if presentation else "xl/workbook.xml"
    if word:
        content_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
        main = "word/document.xml"
    relation_ns = "http://schemas.openxmlformats.org/package/2006/relationships"
    overrides: dict[str, bytes] = {}
    output = io.BytesIO()
    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False)
    with zipfile.ZipFile(io.BytesIO(raw)) as source, zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as target:
        relationships = etree.fromstring(source.read("_rels/.rels"), parser)
        office = next(node for node in relationships if node.get("Type", "").endswith("/officeDocument"))
        if office.get("TargetMode") == "External":
            raise ValueError("external Office main part is not supported")
        original_main = posixpath.normpath(office.get("Target", "").lstrip("/"))
        if single_slide:
            office.set("Target", main)
            overrides["_rels/.rels"] = etree.tostring(relationships)
            overrides[main] = (
                '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                '<p:sldIdLst><p:sldId id="256" r:id="pcs_slide"/></p:sldIdLst></p:presentation>'
            ).encode()
            rels = etree.Element("Relationships", nsmap={None: relation_ns})
            etree.SubElement(rels, "Relationship", Id="pcs_slide",
                             Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide",
                             Target=posixpath.relpath(original_main, "ppt"))
            overrides["ppt/_rels/presentation.xml.rels"] = etree.tostring(rels)
        else:
            main = original_main
        types = etree.fromstring(source.read("[Content_Types].xml"), parser)
        for node in list(types):
            if single_slide and node.get("PartName") == "/" + original_main:
                node.set("ContentType", "application/vnd.openxmlformats-officedocument.presentationml.slide+xml")
            if node.get("PartName") == "/" + main:
                types.remove(node)
        etree.SubElement(types, "{http://schemas.openxmlformats.org/package/2006/content-types}Override",
                         PartName="/" + main, ContentType=content_type)
        overrides["[Content_Types].xml"] = etree.tostring(types)
        for member in source.infolist():
            if member.filename not in overrides:
                target.writestr(member.filename, source.read(member))
        for name, value in overrides.items():
            target.writestr(name, value)
    return output.getvalue()


def _odf_text(node, max_chars: int) -> str:
    text_ns = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"

    def chunks(current):
        if current.text:
            yield current.text
        for child in current:
            if child.tag == text_ns + "s":
                repeat = max(1, int(child.get(text_ns + "c", "1")))
                yield " " * min(repeat, max_chars + 1)
            elif child.tag == text_ns + "line-break":
                yield "\n"
            elif child.tag == text_ns + "tab":
                yield "\t"
            else:
                yield from chunks(child)
            if child.tail:
                yield child.tail

    parts: list[str] = []
    size = 0
    for chunk in chunks(node):
        parts.append(chunk[:max(0, max_chars + 1 - size)])
        size += len(chunk)
        if size > max_chars:
            break
    return "".join(parts)


def _odf_paragraphs(nodes, max_chars: int, separator: str) -> str:
    parts: list[str] = []
    size = 0
    for index, node in enumerate(nodes):
        if index:
            parts.append(separator)
            size += len(separator)
        if size > max_chars:
            break
        text = _odf_text(node, max_chars - size)
        parts.append(text)
        size += len(text)
        if size > max_chars:
            break
    return "".join(parts)


def _odf(raw: bytes, extension: str, max_chars: int) -> tuple[str, bool]:
    from lxml import etree

    _check_archive(raw)
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        root = etree.fromstring(archive.read("content.xml"),
                                etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False))
    ns = {"draw": "urn:oasis:names:tc:opendocument:xmlns:drawing:1.0",
          "text": "urn:oasis:names:tc:opendocument:xmlns:text:1.0",
          "table": "urn:oasis:names:tc:opendocument:xmlns:table:1.0",
          "office": "urn:oasis:names:tc:opendocument:xmlns:office:1.0"}
    parts: list[str] = []
    size = 0
    spreadsheet = extension in {".ods", ".ots"}
    text_document = extension in {".odt", ".ott"}
    pages = [root] if text_document else root.findall(".//table:table" if spreadsheet else ".//draw:page", ns)
    truncated = not spreadsheet and not text_document and len(pages) > MAX_SLIDES

    def rows(page, max_row_chars):
        nonlocal truncated
        number = 1
        for row in page.iter("{" + ns["table"] + "}table-row"):
            values: list[object] = []
            remaining = max_row_chars
            for cell in row:
                if len(values) >= MAX_COLUMNS or remaining < 0:
                    truncated = True
                    break
                value = _odf_paragraphs(cell.findall("text:p", ns), remaining, "\n")
                if not value:
                    for key in ("string-value", "date-value", "time-value", "boolean-value", "value"):
                        attribute = cell.get("{" + ns["office"] + "}" + key)
                        if attribute is not None:
                            value = attribute
                            break
                repeat = max(1, int(cell.get("{" + ns["table"] + "}number-columns-repeated", "1")))
                allowed = min(repeat, MAX_COLUMNS - len(values))
                truncated |= repeat > allowed
                for _ in range(allowed):
                    part = value[:max(0, remaining + 1)]
                    values.append(part)
                    remaining -= len(part) + 4
                    if remaining < 0:
                        truncated = True
                        break
            repeat = max(1, int(row.get("{" + ns["table"] + "}number-rows-repeated", "1")))
            for _ in range(min(repeat, MAX_ROWS + 1)):
                yield number, values
                number += 1
            if number > MAX_ROWS + 1:
                break

    for index, page in enumerate(pages if spreadsheet else pages[:MAX_SLIDES], 1):
        if spreadsheet:
            body, limited = _table(rows(page, max(0, max_chars - size)), max_chars=max_chars - size)
            truncated |= limited
            text = f"\n## Sheet {page.get('{' + ns['table'] + '}name', str(index))}\n" + body
        else:
            prefix = "" if text_document else f"\n## Slide {index}\n\n"
            paragraphs = (node for node in page.iter()
                          if node.tag in {"{" + ns["text"] + "}p", "{" + ns["text"] + "}h"})
            text = prefix + _odf_paragraphs(paragraphs, max(0, max_chars - size - len(prefix)), "\n\n")
        parts.append(text[:max(0, max_chars - size)])
        size += len(text)
        if size > max_chars:
            truncated = True
            break
    return "".join(parts), truncated


_TIMESTAMP = r"(?:\d{1,3}:)?\d{1,2}:\d{2}(?:[.,]\d{1,3})?"
_TIMING = re.compile(rf"^[ \t]*({_TIMESTAMP})[ \t]*-->[ \t]*({_TIMESTAMP})(?:[ \t].*)?$")
_CLOCK = re.compile(r"^(?:(\d{1,3}):)?(\d{1,2}):(\d{2})(?:[.,](\d{1,3}))?$")
_LRC_TAG = re.compile(r"\[(\d{1,3}:\d{2}(?:[.:]\d{1,3})?)\]")
_LRC_META = re.compile(r"^\[([A-Za-z][A-Za-z0-9_.-]*):([^\]]*)\]$")
_LRC_TIME = re.compile(r"^(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?$")
_LRC_OFFSET = re.compile(r"^[+-]?\d+$")
_ASS_TIME = re.compile(r"^(\d{1,2}):(\d{2}):(\d{2})\.(\d{1,3})$")
_ASS_SECTION = re.compile(r"^\[(.+)\]$")
_ASS_OVERRIDE = re.compile(r"\{[^{}]*\}")
_ASS_DEFAULT_FORMAT = ("layer", "start", "end", "style", "name", "marginl", "marginr", "marginv", "effect", "text")
_ASS_KEYS = frozenset({"format", "dialogue", "comment", "picture", "sound", "movie", "command"})
_VTT_BLOCKS = re.compile(r"^(?:NOTE|STYLE|REGION)(?:[ \t]|$)")
_VTT_HEADER = re.compile(r"^[ \t]*WEBVTT(?:[ \t]|$)")
_VTT_TIMESTAMP_MAP = re.compile(r"^X-TIMESTAMP-MAP[ \t]*=")
_INLINE_TAG = re.compile(
    r"</?(?:b|i|u|c|v|lang|ruby|rt|rp|font|span)(?:\.[A-Za-z0-9_-]+)*(?:\s[^<>]*)?>"
    r"|<\d{1,3}:\d{2}(?::\d{2})?[.,]\d{1,3}>",
    re.IGNORECASE,
)


def _clock_seconds(value: str) -> float | None:
    """Return SRT/WebVTT seconds, or None when a field is outside its legal range."""
    match = _CLOCK.match(value)
    if match is None:
        return None
    hours, minutes, seconds, fraction = match.groups()
    if int(minutes) > 59 or int(seconds) > 59:
        return None
    return int(hours or 0) * 3600 + int(minutes) * 60 + int(seconds) + int((fraction or "").ljust(3, "0")) / 1000


def _lrc_seconds(value: str) -> float | None:
    """Return LRC seconds, where minutes are unbounded but seconds stay below 60."""
    match = _LRC_TIME.match(value)
    if match is None:
        return None
    minutes, seconds, fraction = match.groups()
    if int(seconds) > 59:
        return None
    return int(minutes) * 60 + int(seconds) + int((fraction or "").ljust(3, "0")) / 1000


def _ass_seconds(value: str) -> float | None:
    """Return ASS/SSA event seconds, or None when a field is outside its legal range."""
    match = _ASS_TIME.match(value)
    if match is None:
        return None
    hours, minutes, seconds, fraction = match.groups()
    if int(minutes) > 59 or int(seconds) > 59:
        return None
    return int(hours) * 3600 + int(minutes) * 60 + int(seconds) + int(fraction.ljust(3, "0")) / 1000


def _lrc_label(seconds: float) -> str:
    total = round(max(0.0, seconds) * 1000)
    minutes, remainder = divmod(total, 60_000)
    whole, millis = divmod(remainder, 1000)
    return f"{minutes:02d}:{whole:02d}.{millis:03d}"


def _cue_lines(body: str, *, references: bool = False) -> list[str]:
    """Keep readable subtitle text and neutralize Markdown link/image syntax."""
    text = _INLINE_TAG.sub("", body)
    if references:
        # WebVTT resolves character references after its markup is parsed.
        text = html.unescape(text)
    lines = []
    for line in text.split("\n"):
        line = line.strip()
        if not line:
            continue
        lines.append(line.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]").replace("<", "\\<"))
    return lines


def _timed_cues(text: str, *, webvtt: bool = False) -> tuple[list[tuple[str, str]], int, int]:
    """Read SRT and WebVTT cue blocks; report cues, dropped cues and unreadable text.

    A block whose timing line is shaped like a cue but carries an out-of-range
    field or a reversed range is dropped. A non-blank line outside any cue
    block, other than an identifier or WebVTT metadata, is unreadable text.
    """
    if webvtt and not re.match(r"^[ \t]*WEBVTT(?:[ \t\r\n]|$)", text):
        raise ValueError("subtitle is not a WebVTT file")
    lines = text.split("\n")
    cues: list[tuple[str, str]] = []
    broken = stray = 0
    index = 0
    while index < len(lines):
        line = lines[index]
        if webvtt and index == 0 and _VTT_HEADER.match(line):
            index += 1
            # Metadata ends at the first blank line. Preserve a cue even
            # when the separator is missing, including malformed timings.
            while index < len(lines) and lines[index].strip() and "-->" not in lines[index]:
                index += 1
            continue
        if webvtt and _VTT_TIMESTAMP_MAP.match(line):
            index += 1
            continue
        if webvtt and _VTT_BLOCKS.match(line):
            while index < len(lines) and lines[index].strip():
                index += 1
            continue
        timing = _TIMING.match(line)
        if timing is None:
            if line.strip() and not (index + 1 < len(lines) and _TIMING.match(lines[index + 1])):
                stray += 1
            index += 1
            continue
        index += 1
        body: list[str] = []
        while index < len(lines):
            current = lines[index]
            if not current.strip() or _TIMING.match(current):
                break
            if current.strip().isdigit() and index + 1 < len(lines) and _TIMING.match(lines[index + 1]):
                break
            body.append(current)
            index += 1
        start, end = _clock_seconds(timing[1]), _clock_seconds(timing[2])
        if start is None or end is None or end < start:
            broken += 1
            continue
        cues.append((f"{timing[1]} --> {timing[2]}", "\n".join(body)))
    return cues, broken, stray


def _ass_column(parts: list[str], fields: dict[str, int], name: str, text_index: int) -> str:
    """Read one event column; columns after Text are counted from the end."""
    index = fields[name]
    if index > text_index:
        index = len(parts) - (len(fields) - index)
    return parts[index].strip()


def _ass_format(value: str) -> dict[str, int] | None:
    """Map Format columns to indices, rejecting duplicates and missing required fields."""
    names = [field.strip().casefold() for field in value.split(",")]
    if any(not name for name in names) or len(set(names)) != len(names):
        return None
    if not {"start", "end", "text"} <= set(names):
        return None
    return {name: index for index, name in enumerate(names)}


def _ass_cues(text: str) -> tuple[list[tuple[str, str]], int, int]:
    """Read ASS/SSA dialogue events, locating every field through the Format line.

    Fields after Text belong to the trailing columns, so Text keeps its own
    commas and those trailing columns are read from the end of the line.
    Semicolon lines are comments. A Format line without unique Start, End and
    Text columns makes the following events unusable. An event with a missing
    column, an out-of-range time or a reversed range is dropped; an unknown or
    colon-less line in [Events] is unreadable.
    """
    lines = text.split("\n")
    if not any(_ASS_SECTION.match(line.strip()) for line in lines):
        raise ValueError("subtitle is not an ASS/SSA file")
    section = ""
    fields: dict[str, int] | None = None
    format_valid = True
    cues: list[tuple[str, str]] = []
    broken = stray = 0
    for line in lines:
        stripped = line.strip()
        header = _ASS_SECTION.match(stripped)
        if header is not None:
            section = header[1].strip().casefold()
            fields = None
            format_valid = True
            continue
        if section != "events" or not stripped or stripped.startswith(";"):
            continue
        name, separator, value = stripped.partition(":")
        key = name.strip().casefold()
        if not separator or key not in _ASS_KEYS:
            stray += 1
            continue
        if key == "format":
            fields = _ass_format(value)
            format_valid = fields is not None
        elif key == "dialogue":
            if not format_valid:
                broken += 1
                continue
            if fields is None:
                fields = {field: index for index, field in enumerate(_ASS_DEFAULT_FORMAT)}
            parts = value.split(",")
            text_index = fields["text"]
            if "start" not in fields or "end" not in fields or len(parts) < len(fields):
                broken += 1
                continue
            trailing = len(fields) - 1 - text_index
            text_parts = parts[text_index:len(parts) - trailing] if trailing else parts[text_index:]
            start = _ass_column(parts, fields, "start", text_index)
            end = _ass_column(parts, fields, "end", text_index)
            started, ended = _ass_seconds(start), _ass_seconds(end)
            if started is None or ended is None or ended < started:
                broken += 1
                continue
            body = _ASS_OVERRIDE.sub("", ",".join(text_parts)).replace("\\N", "\n").replace("\\n", "\n")
            cues.append((f"{start} --> {end}", body.replace("\\h", " ")))
    return cues, broken, stray


def _lrc_cues(text: str) -> tuple[list[tuple[str, str]], int, int, int | None]:
    """Read LRC lyric lines, expanding every leading time tag into its own cue.

    The first valid [offset:] tag carries the original millisecond value and
    follows the common additive convention: it is added to every cue wherever
    it sits in the file, and the result is clamped at zero. A tag with
    out-of-range seconds is dropped; an untagged non-blank line that is not
    metadata is unreadable text.
    """
    events: list[tuple[list[tuple[str, float | None]], str]] = []
    broken = stray = 0
    offset: int | None = None
    for line in text.split("\n"):
        line = line.strip()
        meta = _LRC_META.match(line)
        if meta is not None:
            if meta[1].casefold() == "offset" and offset is None and _LRC_OFFSET.match(meta[2].strip()):
                offset = int(meta[2].strip())
            continue
        labels: list[tuple[str, float | None]] = []
        position = 0
        while True:
            tag = _LRC_TAG.match(line, position)
            if tag is None:
                break
            labels.append((tag[1], _lrc_seconds(tag[1])))
            position = tag.end()
        if not labels:
            if line:
                stray += 1
            continue
        events.append((labels, line[position:]))
    shift = (offset or 0) / 1000
    cues: list[tuple[str, str]] = []
    for labels, body in events:
        for label, seconds in labels:
            if seconds is None:
                broken += 1
            elif shift:
                cues.append((_lrc_label(seconds + shift), body))
            else:
                cues.append((label, body))
    return cues, broken, stray, offset


def _cue_markdown(cues: Iterable[tuple[str, str]], max_chars: int, *, references: bool = False) -> tuple[str, bool]:
    parts: list[str] = []
    size = 0
    truncated = False
    for label, body in cues:
        lines = _cue_lines(body, references=references)
        if not lines:
            continue
        text = f"- [{label}] {lines[0]}\n" + "".join(f"  {line}\n" for line in lines[1:])
        if size + len(text) > max_chars:
            truncated = True
            break
        parts.append(text)
        size += len(text)
    return "".join(parts), truncated


def _subtitle(raw: bytes, extension: str, max_chars: int) -> tuple[str, bool, bool, dict[str, object]]:
    """Render one subtitle file, reporting whether any event was dropped.

    Only a file without any readable cue and without dropped or unreadable
    content renders empty; losing everything to damage fails the single file.
    """
    text = _decode(raw)
    if "\x00" in text:
        raise ValueError("subtitle contains binary data")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if not text.strip():
        return "", False, False, {}
    metadata: dict[str, object] = {}
    if extension == ".lrc":
        cues, broken, stray, offset = _lrc_cues(text)
        if offset is not None:
            metadata["lrc_offset_ms"] = offset
    elif extension in {".ass", ".ssa"}:
        cues, broken, stray = _ass_cues(text)
    else:
        cues, broken, stray = _timed_cues(text, webvtt=extension == ".vtt")
    content, truncated = _cue_markdown(cues, max_chars, references=extension == ".vtt")
    if not content and (broken or stray):
        raise ValueError("subtitle has no readable cues")
    return content, truncated, bool(broken or stray), metadata


def render_document(raw: bytes, extension: str, origin: str, max_chars: int) -> dict[str, object]:
    """Render one bounded input without changing the original file or network."""
    if extension == ".pdf-images":
        return _pdf_images(raw)
    degraded = False
    truncated = False
    extra: dict[str, object] = {}
    if extension in {".html", ".htm"}:
        text, degraded = _html(raw, origin)
    elif extension in {".csv", ".tsv"}:
        csv.field_size_limit(20 * 1024 * 1024)
        reader = csv.reader(io.StringIO(_decode(raw), newline=""), delimiter="\t" if extension == ".tsv" else ",")
        text, truncated = _table(((number, list(row)) for number, row in enumerate(reader, 1)), max_chars=max_chars)
    elif extension == ".xlsx":
        text, truncated = _xlsx(raw, max_chars)
    elif extension == ".xls":
        text, truncated = _xls(raw, max_chars)
    elif extension == ".pptx":
        text, truncated = _pptx(raw, max_chars)
    elif extension in {".docm", ".dotx", ".dotm"}:
        text, truncated = _word(raw, max_chars)
    elif extension in {".pptm", ".potx", ".potm", ".ppsx", ".ppsm", ".ppam", ".sldx", ".sldm"}:
        normalized = _office_package(raw, presentation=True, single_slide=extension in {".sldx", ".sldm"})
        text, truncated = _pptx(normalized, max_chars)
    elif extension in {".xlsm", ".xltx", ".xltm", ".xlam"}:
        text, truncated = _xlsx(_office_package(raw, presentation=False), max_chars)
    elif extension in {".xlt", ".xla", ".xlw"}:
        text, truncated = _xls(raw, max_chars)
    elif extension == ".xlsb":
        text, truncated = _xlsb(raw, max_chars)
    elif extension in {".odt", ".ott", ".ods", ".ots", ".odp", ".otp"}:
        text, truncated = _odf(raw, extension, max_chars)
    elif extension in _SUBTITLE_EXTENSIONS:
        text, truncated, degraded, extra = _subtitle(raw, extension, max_chars)
    else:
        raise ValueError("unsupported local document format")
    text = _clean_markdown(text)
    metadata: dict[str, object] = {
        "content_format": "markdown", "converter_version": 1, "conversion_degraded": degraded,
    }
    metadata.update(extra)
    return {
        "content": text[:max_chars], "content_truncated": truncated or len(text) > max_chars,
        "conversion_metadata": metadata,
    }


def _pdf_images(raw: bytes) -> dict[str, object]:
    """Render a bounded set of graphical PDF pages inside the existing worker."""
    import pdfplumber

    images = []
    total = 0
    truncated = False
    with pdfplumber.open(io.BytesIO(raw)) as pdf:
        for index, page in enumerate(pdf.pages, 1):
            if not (page.images or page.curves or page.lines or page.rects) and page.chars:
                continue
            if len(images) >= 8:
                truncated = True
                break
            # Bound dimensions before allocating the bitmap. Very large sheets
            # use a lower resolution rather than exhausting parser memory.
            resolution = min(96, 72 * (2_000_000 / max(1, page.width * page.height)) ** 0.5)
            output = io.BytesIO()
            page.to_image(resolution=resolution).original.save(output, format="PNG")
            data = output.getvalue()
            total += len(data)
            if len(data) > 8 * 1024 * 1024 or total > 64 * 1024 * 1024:
                raise ValueError("PDF image output exceeds limit")
            images.append({"page": index, "data": base64.b64encode(data).decode("ascii")})
    return {"content": "", "content_truncated": False, "images": images,
            "conversion_metadata": {"visual_truncated": truncated}}


if __name__ == "__main__":
    # The base interpreter must use this venv's installed parsing dependencies.
    sys.path[:] = json.loads(sys.argv[4])
    try:
        source_path = Path(sys.argv[2])
        with source_path.open("rb") as source:
            source_bytes = source.read(20 * 1024 * 1024 + 1)
        if len(source_bytes) > 20 * 1024 * 1024:
            raise ValueError("local document exceeds size limit")
        rendered = render_document(source_bytes, sys.argv[1], source_path.resolve().as_uri(), int(sys.argv[3]))
        rendered["source_hash"] = hashlib.sha256(source_bytes).hexdigest()
    except Exception as exc:
        rendered = {"error": type(exc).__name__}
    # stdout carries a JSON protocol, not application logging.
    json.dump(rendered, sys.stdout, ensure_ascii=True)
