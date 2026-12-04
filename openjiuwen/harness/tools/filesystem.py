# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import base64
import difflib
import hashlib
import io
import json
import os
import pathlib
import posixpath
import re
import shlex
import sys
import zipfile
import asyncio
import shutil
import threading
import time
import weakref
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Dict, Any, AsyncIterator, Iterable, List, Optional, Tuple

import pdfplumber

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.session import get_current_session
from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.tool.base import Tool
from openjiuwen.core.sys_operation import OperationMode, SysOperation
from openjiuwen.core.sys_operation.cwd import get_agent_history_root, get_cwd, get_cwd_remote
from openjiuwen.harness.prompts.tools import ToolCardBuildOptions, build_tool_card
from openjiuwen.harness.tools.base_tool import ToolOutput


_FILE_EDIT_LOCKS: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
_FILE_EDIT_LOCKS_GUARD = threading.Lock()


def _get_file_edit_lock(file_path: str) -> asyncio.Lock:
    """Return the process-wide edit transaction lock for a normalized path."""
    key = os.path.normcase(os.path.abspath(file_path))
    with _FILE_EDIT_LOCKS_GUARD:
        lock = _FILE_EDIT_LOCKS.get(key)
        if lock is None:
            lock = asyncio.Lock()
            _FILE_EDIT_LOCKS[key] = lock
        return lock

# Device files that would block indefinitely or produce infinite output.
_BLOCKED_DEVICE_PATHS: frozenset = frozenset({
    "/dev/zero", "/dev/random", "/dev/urandom", "/dev/full",
    "/dev/stdin", "/dev/tty", "/dev/console",
    "/dev/stdout", "/dev/stderr",
    "/dev/fd/0", "/dev/fd/1", "/dev/fd/2",
})

# Binary file extensions that are not directly readable as text.
# PDF and image extensions are handled separately and are NOT in this set.
_BINARY_EXTENSIONS: frozenset = frozenset({
    ".exe", ".dll", ".so", ".dylib", ".bin", ".obj", ".o", ".a", ".lib",
    ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar",
    ".pyc", ".pyo", ".class", ".wasm",
    ".db", ".sqlite", ".sqlite3",
})

# Office document extensions (ZIP-based binary containers, need dedicated parsers).
_OFFICE_DOC_EXTENSIONS: frozenset = frozenset({
    ".docx", ".doc", ".xlsx", ".xls", ".pptx", ".ppt",
})

# Inline-image budget for read_file native multimodal: raw bytes and longest
# side. The byte budget is derived from the provider-side per-image cap instead
# of the token budget: the blob is base64-encoded into the data URI, so 3.6 MB
# of raw bytes becomes ~4.8 MB of base64, below the 5 MB per-image limit
# enforced by providers such as Anthropic and still leaving room for the
# "data:...;base64," prefix. The longest side stays at 2048px so reference
# images (e.g. a 1900x1600 PPT slide) are not downscaled before the model sees
# them; the shrink pipeline only fires when either limit is exceeded.
READ_IMAGE_MAX_BYTES = 3_600_000
READ_IMAGE_MAX_DIMENSION = 2048


# Cap concurrent PIL/shrink/base64 work offloaded via asyncio.to_thread so a
# burst of read_file(image) calls cannot saturate the default executor shared
# with PDF/Office/history offloads. Excess callers await the semaphore on the
# event loop (non-blocking) before entering the thread pool.
def _read_image_cpu_concurrency() -> int:
    raw = os.environ.get("OPENJIUWEN_READ_IMAGE_CPU_CONCURRENCY", "4")
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return 4


READ_IMAGE_CPU_CONCURRENCY = _read_image_cpu_concurrency()
_read_image_cpu_sema: Optional[asyncio.Semaphore] = None
_read_image_cpu_sema_loop: Optional[asyncio.AbstractEventLoop] = None
_read_image_cpu_sema_guard = threading.Lock()


def _get_read_image_cpu_semaphore() -> asyncio.Semaphore:
    """Return a per-event-loop semaphore limiting concurrent image CPU work."""
    global _read_image_cpu_sema, _read_image_cpu_sema_loop
    loop = asyncio.get_running_loop()
    with _read_image_cpu_sema_guard:
        if _read_image_cpu_sema is None or _read_image_cpu_sema_loop is not loop:
            _read_image_cpu_sema = asyncio.Semaphore(READ_IMAGE_CPU_CONCURRENCY)
            _read_image_cpu_sema_loop = loop
        return _read_image_cpu_sema


def _is_office_doc_path(file_path: str) -> bool:
    _, ext = os.path.splitext(file_path.lower())
    return ext in _OFFICE_DOC_EXTENSIONS


_OFFICE_WRITE_EXTENSIONS: frozenset = frozenset({".docx", ".xlsx", ".pptx"})


def _office_write_unsupported_error(file_path: str, tool_name: str) -> str:
    ext = os.path.splitext(file_path.lower())[1] or ".xls"
    return (
        f"Cannot modify legacy Office documents ({ext}) with {tool_name}. "
        "Convert to .docx / .xlsx / .pptx first, then retry."
    )


def _detect_embedded_images(file_path: str, media_prefix: str) -> list[str]:
    """List embedded media filenames inside a zip-based Office document.

    Returns an empty list when the file is not a valid zip or has no media.
    Best-effort signal only — does not extract or process the images.
    """
    try:
        with zipfile.ZipFile(file_path) as zf:
            return [
                n.rsplit("/", 1)[-1]
                for n in zf.namelist()
                if n.startswith(media_prefix) and not n.endswith("/")
            ]
    except (zipfile.BadZipFile, OSError):
        return []


def _embedded_images_hint(
    file_path: str,
    media_prefix: str,
    doc_label: str,
    *,
    native_multimodal: bool = False,
) -> str:
    """Build a hint appended to read_file output when embedded images exist.

    ``native_multimodal`` 与 ``_read_image`` 的像素内联开关同源：开启时引导
    read_file 读图（像素直接进上下文），关闭时才指路 VQA。两条链路的提示必须
    与模型实际能力一致——多模态模型收到"去调 VQA"会绕开原生视觉，纯文本模型
    收到"直接看图"则既看不到像素又不敢用兜底工具。
    """
    media = _detect_embedded_images(file_path, media_prefix)
    if not media:
        return ""
    names = ", ".join(media[:10])
    if len(media) > 10:
        names += f", … (+{len(media) - 10} more)"
    extraction = (
        f"\n\n[该{doc_label}包含 {len(media)} 张嵌入图片（{media_prefix}{names}）。"
        f"如需理解图片内容，请先用 Python 解包提取"
        f"（{doc_label}是 zip 格式，图片在 {media_prefix} 目录），"
    )
    if native_multimodal:
        return extraction + (
            f"然后用 read_file 读取提取出的图片文件，"
            f"像素会作为图像内容直接进入你的上下文。]"
        )
    return extraction + f"然后调用 visual_question_answering 工具识别。]"


_PPTX_SLIDE_RELS_RE = re.compile(r"^ppt/slides/_rels/slide(\d+)\.xml\.rels$")
_PPTX_LAYOUT_RELS_RE = re.compile(r"^ppt/slideLayouts/_rels/slideLayout(\d+)\.xml\.rels$")
_PPTX_MASTER_RELS_RE = re.compile(r"^ppt/slideMasters/_rels/slideMaster(\d+)\.xml\.rels$")
_PPTX_MEDIA_TARGET_RE = re.compile(r'Target="[^"]*media/([^"]+)"')
_PPTX_LAYOUT_TARGET_RE = re.compile(r'Target="[^"]*slideLayouts/slideLayout(\d+)\.xml"')
_PPTX_MASTER_TARGET_RE = re.compile(r'Target="[^"]*slideMasters/slideMaster(\d+)\.xml"')


def _media_targets(content: str) -> list[str]:
    """Media file names referenced by a .rels XML blob."""
    return _PPTX_MEDIA_TARGET_RE.findall(content)


def _pptx_rels_tables(
    zf: zipfile.ZipFile,
) -> tuple[dict[int, list[str]], dict[int, int], dict[int, list[str]], dict[int, int], dict[int, list[str]]]:
    """Parse slide/layout/master .rels into (slide_own, slide_layout, layout_media, layout_master, master_media)."""
    names = zf.namelist()

    def _read(name: str) -> str:
        return zf.read(name).decode("utf-8", errors="ignore")

    slide_own: dict[int, list[str]] = {}
    slide_layout: dict[int, int] = {}
    layout_media: dict[int, list[str]] = {}
    layout_master: dict[int, int] = {}
    master_media: dict[int, list[str]] = {}
    for name in names:
        m = _PPTX_SLIDE_RELS_RE.match(name)
        if m:
            content = _read(name)
            no = int(m.group(1))
            slide_own[no] = _media_targets(content)
            lm = _PPTX_LAYOUT_TARGET_RE.search(content)
            if lm:
                slide_layout[no] = int(lm.group(1))
            continue
        m = _PPTX_LAYOUT_RELS_RE.match(name)
        if m:
            content = _read(name)
            no = int(m.group(1))
            layout_media[no] = _media_targets(content)
            mm = _PPTX_MASTER_TARGET_RE.search(content)
            if mm:
                layout_master[no] = int(mm.group(1))
            continue
        m = _PPTX_MASTER_RELS_RE.match(name)
        if m:
            master_media[int(m.group(1))] = _media_targets(_read(name))
    return slide_own, slide_layout, layout_media, layout_master, master_media


def _merge_unique(*sources: list[str]) -> list[str]:
    """Concatenate lists keeping first occurrence order (dedup)."""
    out: list[str] = []
    for source in sources:
        for f in source:
            if f not in out:
                out.append(f)
    return out


_PPTX_PRESENTATION_RELS_RE = re.compile(r"^ppt/_rels/presentation\.xml\.rels$")


def _pptx_presentation_order(zf: zipfile.ZipFile) -> list[int]:
    """Slide FILE numbers in presentation order (from presentation.xml sldIdLst).

    slideN.xml 的 N 不代表播放顺序：用户在 PowerPoint 里调页后，文件名不变、
    presentation.xml 的 sldIdLst 顺序才是真实页序。返回按播放顺序排列的
    slide 文件编号列表；解析失败返回空列表（调用方退回文件编号序）。

    用命名空间感知的 XML 解析（xml.etree.ElementTree）而非正则——.rels 的
    Relationship 元素属性顺序不保证（Id/Target 可换序），正则按固定顺序匹配
    会漏掉合法文件。
    """
    import xml.etree.ElementTree as ET

    if "ppt/presentation.xml" not in zf.namelist():
        return []

    # rId -> slide 文件编号（属性顺序无关）
    rels_target: dict[str, int] = {}
    for name in zf.namelist():
        if not _PPTX_PRESENTATION_RELS_RE.match(name):
            continue
        try:
            root = ET.fromstring(zf.read(name))
        except ET.ParseError:
            return []
        for rel in root:
            rid = rel.get("Id", "")
            target = rel.get("Target", "")
            match = re.search(r"slide(\d+)\.xml$", target)
            if rid and match:
                rels_target[rid] = int(match.group(1))
        break
    if not rels_target:
        return []

    # sldIdLst 顺序 = 播放顺序
    try:
        pres_root = ET.fromstring(zf.read("ppt/presentation.xml"))
    except ET.ParseError:
        return []
    order: list[int] = []
    for sldid in pres_root.iter("{http://schemas.openxmlformats.org/presentationml/2006/main}sldId"):
        rid = sldid.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id", "")
        slide_no = rels_target.get(rid)
        if slide_no is not None and slide_no not in order:
            order.append(slide_no)
    return order


def _pptx_embedded_images_hint(
    file_path: str, *, native_multimodal: bool = False
) -> str:
    """Per-slide image mapping for pptx — resolves the slide→layout→master inheritance.

    Images often live on layouts/masters (backgrounds, logos) rather than the slide
    itself; without the inheritance chain the model cannot tell which page shows
    which image. Falls back to the flat hint when rels parsing fails.
    """
    try:
        with zipfile.ZipFile(file_path) as zf:
            media = [n for n in zf.namelist() if n.startswith("ppt/media/") and not n.endswith("/")]
            if not media:
                return ""
            slide_own, slide_layout, layout_media, layout_master, master_media = _pptx_rels_tables(zf)
            presentation_order = _pptx_presentation_order(zf)
    except (zipfile.BadZipFile, OSError):
        return ""

    if not slide_own:
        return _embedded_images_hint(
            file_path, "ppt/media/", "PPT 演示文稿", native_multimodal=native_multimodal
        )

    # 每页有效图片 = 自有 + 版式继承 + 母版继承（去重保序）
    slide_effective: dict[int, list[str]] = {}
    for no in sorted(slide_own):
        layout_no = slide_layout.get(no, 0)
        master_no = layout_master.get(layout_no, 0)
        slide_effective[no] = _merge_unique(
            slide_own.get(no, []),
            layout_media.get(layout_no, []),
            master_media.get(master_no, []),
        )
    # 页序以 presentation.xml 的 sldIdLst 为准（文件编号 ≠ 播放顺序）；
    # 解析失败退回文件编号序。正文提取（python-pptx）同样按播放顺序编号，
    # 两边对齐后模型看到的页码才一致。
    order = presentation_order or sorted(slide_own)
    ordered_slides = [no for no in order if no in slide_effective]
    ordered_slides += [no for no in sorted(slide_effective) if no not in order]
    mapped = {f for files in slide_effective.values() for f in files}
    orphan = [m.rsplit("/", 1)[-1] for m in media if m.rsplit("/", 1)[-1] not in mapped]
    groups = "；".join(
        f"Slide {pos}（{'、'.join(slide_effective[no])}）"
        for pos, no in enumerate(ordered_slides, 1)
        if slide_effective[no]
    )
    if orphan:
        groups += f"；未挂载到具体页（{'、'.join(orphan[:8])}{'…' if len(orphan) > 8 else ''}）"
    extraction = (
        f"\n\n[该PPT 演示文稿包含 {len(media)} 张嵌入图片，分布：{groups}。"
        f"如需理解图片内容，请先用 Python 解包提取"
        f"（PPT 演示文稿是 zip 格式，图片在 ppt/media/ 目录），"
    )
    if native_multimodal:
        return extraction + (
            f"然后用 read_file 读取提取出的图片文件，"
            f"像素会作为图像内容直接进入你的上下文。]"
        )
    return extraction + f"然后调用 visual_question_answering 工具识别。]"


def _read_docx_text(file_path: str) -> str:
    """Pure text/table extraction from a .docx file (no presentation hints).

    嵌入图片提示在 ReadFileTool 展示层包装处追加（_read_docx 等）——底层保持
    纯提取，写入/编辑路径复用本函数时绝不会把提示文案写回文件。
    """
    from docx import Document

    doc = Document(file_path)
    parts: list[str] = []

    for para in doc.paragraphs:
        text = para.text.strip()
        if not text:
            continue
        style_name = para.style.name if para.style else ""
        if style_name == "Title":
            parts.append(f"# {text}")
        elif style_name.startswith("Heading"):
            try:
                level = int(style_name.split()[-1])
            except (ValueError, IndexError):
                level = 1
            parts.append(f"{'#' * (level + 1)} {text}")
        else:
            parts.append(text)

    for table in doc.tables:
        if not table.rows:
            continue
        table_lines = []
        header_cells = [cell.text.replace("|", "\\|").strip() for cell in table.rows[0].cells]
        table_lines.append("| " + " | ".join(header_cells) + " |")
        table_lines.append("| " + " | ".join("---" for _ in header_cells) + " |")
        for row in table.rows[1:]:
            cells = [cell.text.replace("|", "\\|").strip() for cell in row.cells]
            table_lines.append("| " + " | ".join(cells) + " |")
        parts.append("\n".join(table_lines))

    return "\n\n".join(parts)


def _read_xlsx_text(file_path: str) -> str:
    """Pure data extraction from an .xlsx file (no presentation hints)."""
    from openpyxl import load_workbook

    parts: list[str] = []

    wb = load_workbook(file_path, read_only=True, data_only=True)
    try:
        for ws in wb.worksheets:
            table_lines = [f"## {ws.title}"]
            first_row = True
            for row in ws.iter_rows(values_only=True):
                cells = [str(c) if c is not None else "" for c in row]
                if not any(cells):
                    continue
                escaped = [c.replace("|", "\\|") for c in cells]
                table_lines.append("| " + " | ".join(escaped) + " |")
                if first_row:
                    table_lines.append("| " + " | ".join("---" for _ in cells) + " |")
                    first_row = False
            parts.append("\n".join(table_lines))
    finally:
        wb.close()

    return "\n\n".join(parts)


def _read_pptx_text(file_path: str) -> str:
    """Pure text extraction from a .pptx file (no presentation hints)."""
    from pptx import Presentation

    prs = Presentation(file_path)
    parts: list[str] = []

    for i, slide in enumerate(prs.slides, 1):
        parts.append(f"## Slide {i}\n")
        for shape in slide.shapes:
            if shape.has_text_frame:
                for para in shape.text_frame.paragraphs:
                    text = para.text.strip()
                    if text:
                        parts.append(text)
            if shape.has_table:
                table = shape.table
                if table.rows:
                    header = [cell.text.replace("|", "\\|").strip() for cell in table.rows[0].cells]
                    parts.append("| " + " | ".join(header) + " |")
                    parts.append("| " + " | ".join("---" for _ in header) + " |")
                    # python-pptx table.rows does not support slicing ([1:]) — use index range.
                    for row_idx in range(1, len(table.rows)):
                        cells = [cell.text.replace("|", "\\|").strip() for cell in table.rows[row_idx].cells]
                        parts.append("| " + " | ".join(cells) + " |")
        parts.append("")

    return "\n".join(parts)


def _read_office_plain_text(file_path: str) -> str:
    """Extract Office plain text for write/edit baselines (no presentation hints).

    底层提取函数均为纯提取（无图片提示），写入/编辑路径直接复用即可——
    提示只在 ReadFileTool 展示层追加，绝无写回污染。
    """
    _, ext = os.path.splitext(file_path.lower())
    if ext == ".docx":
        return _read_docx_text(file_path)
    if ext in {".xlsx", ".xls"}:
        return _read_xlsx_text(file_path)
    if ext in {".pptx", ".ppt"}:
        return _read_pptx_text(file_path)
    raise ValueError(f"Unsupported Office extension: {ext}")


def _office_text_lines(content: str) -> list[str]:
    """Normalize Office write input into non-empty plain-text lines.

    ``read_file`` may render Office docs as Markdown with blank separators
    (``\\n\\n``). Writers intentionally do **not** parse that Markdown; they
    rebuild a plain-text container. Skipping blank lines avoids turning
    paragraph separators into real empty paragraphs / empty spreadsheet rows.
    """
    text = content.replace("\r\n", "\n").replace("\r", "\n")
    return [line for line in text.split("\n") if line.strip()]


def _write_office_document(file_path: str, content: str) -> None:
    """Write plain text into an Office container via temp file + atomic replace.

    This is a full overwrite rebuild, not a Markdown round-trip of ``read_file``
    output. Heading markers / table pipes are treated as literal text.
    """
    _, ext = os.path.splitext(file_path.lower())
    if ext not in _OFFICE_WRITE_EXTENSIONS:
        raise ValueError(_office_write_unsupported_error(file_path, "write_file"))

    abs_path = os.path.abspath(file_path)
    parent = os.path.dirname(abs_path)
    if parent:
        os.makedirs(parent, exist_ok=True)

    lines = _office_text_lines(content)
    tmp_path = f"{abs_path}.{os.getpid()}.{threading.get_ident()}.writing"
    try:
        if ext == ".docx":
            from docx import Document

            doc = Document()
            if not lines:
                doc.save(tmp_path)
            else:
                for line in lines:
                    doc.add_paragraph(line)
                doc.save(tmp_path)
        elif ext == ".xlsx":
            from openpyxl import Workbook

            wb = Workbook()
            ws = wb.active
            ws.title = "Sheet1"
            for row_idx, line in enumerate(lines, 1):
                ws.cell(row=row_idx, column=1, value=line)
            wb.save(tmp_path)
        elif ext == ".pptx":
            from pptx import Presentation
            from pptx.util import Inches, Pt

            prs = Presentation()
            layout = prs.slide_layouts[6] if len(prs.slide_layouts) > 6 else prs.slide_layouts[0]
            slide = prs.slides.add_slide(layout)
            left = top = Inches(0.5)
            width = Inches(9)
            height = Inches(6.5)
            box = slide.shapes.add_textbox(left, top, width, height)
            tf = box.text_frame
            tf.word_wrap = True
            body = lines or [""]
            tf.text = body[0]
            for line in body[1:]:
                p = tf.add_paragraph()
                p.text = line
                p.font.size = Pt(18)
            prs.save(tmp_path)
        else:
            raise ValueError(_office_write_unsupported_error(file_path, "write_file"))

        os.replace(tmp_path, abs_path)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


async def _read_office_plain_text_async(file_path: str) -> str:
    return await asyncio.to_thread(_read_office_plain_text, file_path)


async def _write_office_document_async(file_path: str, content: str) -> None:
    await asyncio.to_thread(_write_office_document, file_path, content)




@dataclass


class _FileReadState:
    """State recorded when a file is read; used by EditFileTool for pre-read validation."""
    mtime_ns: int
    size_bytes: int
    is_partial: bool  # True if only a subset of lines was read (offset > 0 or explicit limit)
    content: Optional[str] = None
    # Cumulative coverage tracking for WriteFileTool's full-file overwrite guard.
    # total_lines: total line count of the file, counted once on first read and cached
    #              (re-counted after the file is detected stale).
    # read_ranges: list of 1-indexed inclusive [start, end] line intervals that have
    #              been read, merged on each read. When the union of ranges covers
    #              [1, total_lines], the file is "logically fully read" even via
    #              partial reads — at which point write_file is allowed.
    total_lines: int = 0
    read_ranges: list = None  # list of (start, end) tuples; None == not yet tracking


@dataclass(frozen=True)


class _ReadStateRecord:
    """Inputs needed to update read coverage for a file."""

    mtime_ns: int
    size_bytes: int
    is_partial: bool
    offset: int = 0
    line_count: int = 0


@dataclass


class _RawTextState:
    content: str
    line_count: int


def _merge_range(ranges: list, new: tuple) -> list:
    """Merge a (start, end) interval into a sorted, non-overlapping list."""
    ranges = list(ranges)
    ranges.append(new)
    ranges.sort()
    merged: list = []
    for start, end in ranges:
        if not merged:
            merged.append([start, end])
            continue
        last = merged[-1]
        if start <= last[1] + 1:  # overlapping or adjacent
            last[1] = max(last[1], end)
        else:
            merged.append([start, end])
    return [(s, e) for s, e in merged]


def _ranges_cover(ranges: list, lo: int, hi: int) -> bool:
    """True when the union of `ranges` fully covers [lo, hi]."""
    covered_to = lo - 1
    for start, end in sorted(ranges):
        if start > covered_to + 1:
            return False  # gap before this range
        covered_to = max(covered_to, end)
        if covered_to >= hi:
            return True
    return covered_to >= hi


def _first_unread_offset(ranges: list) -> int:
    """Return the 0-based offset of the first unread line, given read ranges."""
    covered_to = 0
    for start, end in sorted(ranges or []):
        if start > covered_to + 1:
            return covered_to
        covered_to = max(covered_to, end)
    return covered_to


# Module-level read state registry.
# ReadFileTool populates it on successful text reads.
# EditFileTool consumes it to enforce "must read before edit" and detect external modifications.
_FILE_READ_REGISTRY: Dict[str, _FileReadState] = {}


def _read_text_for_registry(file_path: str) -> str:
    if _is_office_doc_path(file_path):
        return _read_office_plain_text(file_path).replace("\r\n", "\n")
    with open(file_path, "rb") as fh:
        raw = fh.read()
    encoding = "utf-16-le" if raw[:2] == b"\xff\xfe" else "utf-8"
    return raw.decode(encoding, errors="replace").replace("\r\n", "\n")


def refresh_read_state_after_trusted_update(paths: Iterable[str]) -> List[str]:
    """Sync read records after the host rewrote files in place (watermark / attribution header).

    Only refreshes paths that already have a record; keeps partial-read coverage; skips sandbox records.
    Blocking (stat + file read): call it from a worker thread. Returns the refreshed paths.
    """
    wanted = set()
    for path in paths or ():
        text = str(path or "")
        if text and not _is_unc_path(text):
            wanted.add(os.path.normcase(os.path.abspath(text)))
    if not wanted:
        return []

    refreshed: List[str] = []
    for key, state in list(_FILE_READ_REGISTRY.items()):
        if _is_unc_path(key):
            continue
        if os.path.normcase(os.path.abspath(key)) not in wanted:
            continue
        if state.mtime_ns == 0 and state.size_bytes == 0:
            continue
        try:
            st = os.stat(key)
        except OSError:
            continue
        if st.st_mtime_ns == state.mtime_ns and st.st_size == state.size_bytes:
            continue
        try:
            content = _read_text_for_registry(key)
        except Exception as exc:  # unreadable now: keep the old record
            logger.debug("[filesystem] trusted refresh skipped for %s: %s", key, exc)
            continue
        total_lines = len(content.splitlines()) if content else 0
        was_complete = not state.is_partial and (
            state.total_lines == 0
            or (bool(state.read_ranges) and _ranges_cover(state.read_ranges, 1, state.total_lines))
        )
        if was_complete:
            read_ranges = [(1, total_lines)] if total_lines else []
            new_content: Optional[str] = content
        else:
            read_ranges = list(state.read_ranges or [])
            new_content = None
        _FILE_READ_REGISTRY[key] = _FileReadState(
            mtime_ns=st.st_mtime_ns,
            size_bytes=st.st_size,
            is_partial=state.is_partial,
            content=new_content,
            total_lines=total_lines,
            read_ranges=read_ranges,
        )
        refreshed.append(key)
    return refreshed

_HISTORY_LOCK = asyncio.Lock()
_HISTORY_FILE_LOCKS: Dict[str, threading.Lock] = {}
_HISTORY_FILE_LOCKS_GUARD = threading.Lock()
MAX_HISTORY_PER_FILE: int = 100


def _get_history_file_lock(history_path: str) -> threading.Lock:
    """Return the process-wide threading lock for a normalized history file path."""
    key = os.path.normcase(os.path.abspath(history_path))
    with _HISTORY_FILE_LOCKS_GUARD:
        lock = _HISTORY_FILE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _HISTORY_FILE_LOCKS[key] = lock
        return lock


def _write_history_json(history_path: str, history: Dict[str, list]) -> None:
    """Persist a history snapshot with private directory and file permissions."""
    directory = os.path.dirname(history_path)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    if os.name != "nt":
        os.chmod(directory, 0o700)
    tmp = history_path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    if os.name != "nt":
        os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, indent=2)
    os.replace(tmp, history_path)


def _append_op_history_sync(
        history_path: str, file_path: str, entry: Dict[str, Any]) -> None:
    """Holds the per-history-file threading lock; caller additionally holds _HISTORY_LOCK."""
    with _get_history_file_lock(history_path):
        history: Dict[str, list] = {}
        if os.path.exists(history_path):
            with open(history_path, "r", encoding="utf-8") as f:
                history = json.load(f)
        entries = history.setdefault(file_path, [])
        entries.append(entry)
        if len(entries) > MAX_HISTORY_PER_FILE:
            history[file_path] = entries[-MAX_HISTORY_PER_FILE:]
        _write_history_json(history_path, history)


async def _append_op_history(history_path: str, file_path: str, action: str,
                              old_content: Optional[str], new_content: Optional[str]) -> None:
    """Append a write/edit/delete operation to the per-workspace history JSON file.

    Read-modify-write runs in a worker thread. Concurrent writers for the same
    history file are serialised by a threading lock; a process-wide asyncio lock
    still queues coroutines as before. The JSON file is the single source of
    truth; there is no in-memory cache.
    """
    entry = {
        "action": action,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "old_content": old_content,
        "new_content": new_content,
    }
    try:
        async with _HISTORY_LOCK:
            await asyncio.to_thread(_append_op_history_sync, history_path, file_path, entry)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[_append_op_history] Failed to persist file op history to %s: %s", history_path, exc)


def _parse_rm_targets(command: str) -> List[str]:
    """Extract explicit, non-glob file paths from a simple rm command.

    Returns empty list for compound commands, glob patterns, or recursive flags.
    """
    stripped = command.strip()
    if any(op in stripped for op in ('|', ';', '&&', '||', '\n', '`', '$(')):
        return []
    try:
        parts = shlex.split(stripped)
    except ValueError:
        return []
    if not parts or os.path.basename(parts[0]) != 'rm':
        return []
    targets = []
    for part in parts[1:]:
        if part.startswith('-'):
            if any(c in part for c in ('r', 'R')):
                return []  # recursive deletion — leave to post-execution cross-reference
            continue
        if any(c in part for c in ('*', '?', '[', '{')):
            continue  # glob pattern — leave to post-execution cross-reference
        targets.append(part)
    return targets


def _parse_ps_remove_targets(command: str) -> List[str]:
    """Extract explicit, non-glob file paths from a simple PowerShell Remove-Item command.

    Handles Remove-Item and its aliases (rm, del, ri, erase).
    Returns empty list for recursive deletions, wildcards, or compound commands.
    """
    stripped = command.strip()
    if any(op in stripped for op in ('|', ';', '\n', '`')):
        return []

    remove_aliases = ('remove-item', 'ri', 'rm', 'del', 'erase')
    cmd_lower = stripped.lower()
    matched_alias = next(
        (a for a in remove_aliases if cmd_lower.startswith(a + ' ') or cmd_lower == a),
        None,
    )
    if not matched_alias:
        return []

    rest = stripped[len(matched_alias):].strip()

    # Reject recursive deletions
    if re.search(r'-Recurse\b', rest, re.IGNORECASE):
        return []

    # Strip value-less flags so they don't interfere with path extraction
    rest = re.sub(r'-(?:Force|WhatIf|Confirm|Verbose)\b', '', rest, flags=re.IGNORECASE).strip()
    # Strip -ErrorAction <value>
    rest = re.sub(r'-ErrorAction\s+\S+', '', rest, flags=re.IGNORECASE).strip()

    # Handle named -Path or -LiteralPath flag
    path_match = re.search(r'-(?:Path|LiteralPath)\s+(["\']?)(.+?)\1(?:\s|$)', rest, re.IGNORECASE)
    if path_match:
        path = path_match.group(2).strip()
        return [] if any(c in path for c in ('*', '?', '[')) else [path]

    # Positional paths — strip surrounding quotes, skip flags and wildcards
    targets = []
    for token in rest.split():
        if token.startswith('-'):
            continue
        token = token.strip('"\'')
        if any(c in token for c in ('*', '?', '[')):
            continue
        targets.append(token)
    return targets


async def _record_rm_targets_before_deletion(
        history_path: str, file_paths: List[str], operation: "SysOperation") -> None:
    """Read and record explicit rm targets into history before the rm command runs."""
    cwd = get_cwd()
    for raw_path in file_paths:
        try:
            p = pathlib.Path(raw_path).expanduser()
            abs_path = str((pathlib.Path(cwd) / p).resolve() if not p.is_absolute() else p.resolve())
        except Exception as exc:  # noqa: BLE001
            logger.warning("[_record_rm_targets_before_deletion] path resolve failed %s: %s", raw_path, exc)
            continue
        if not os.path.isfile(abs_path):
            continue
        try:
            res = await operation.fs().read_file(abs_path)
            if res.code != StatusCode.SUCCESS.code:
                continue
            content = res.data.content if res.data else ""
            if isinstance(content, bytes):
                content = content.decode("utf-8", errors="replace")
            await _append_op_history(history_path, abs_path, "delete", content, None)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[_record_rm_targets_before_deletion] %s: %s", abs_path, exc)


def _detect_and_record_deletions_sync(history_path: str) -> None:
    """Scan history and record delete entries for paths that no longer exist."""
    with _get_history_file_lock(history_path):
        if not os.path.exists(history_path):
            return
        with open(history_path, "r", encoding="utf-8") as f:
            history: Dict[str, list] = json.load(f)
        now = datetime.now(timezone.utc).isoformat()
        deletions_added = False
        for file_path, entries in history.items():
            if not entries:
                continue
            if entries[-1].get("action") == "delete":
                continue
            if not os.path.exists(file_path):
                old_content = entries[-1].get("new_content")
                entries.append({
                    "action": "delete",
                    "timestamp": now,
                    "old_content": old_content,
                    "new_content": None,
                })
                if len(entries) > MAX_HISTORY_PER_FILE:
                    history[file_path] = entries[-MAX_HISTORY_PER_FILE:]
                deletions_added = True
        if not deletions_added:
            return
        _write_history_json(history_path, history)


async def _detect_and_record_deletions(history_path: str) -> None:
    """After bash execution, scan history to detect and record files that no longer exist.

    Read-modify-write runs in a worker thread. Uses the same per-history-file
    threading lock as append so deletion detection and append do not interleave.
    """
    try:
        async with _HISTORY_LOCK:
            await asyncio.to_thread(_detect_and_record_deletions_sync, history_path)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[_detect_and_record_deletions] %s: %s", history_path, exc)


class MaxFileReadTokenExceededError(Exception):
    """Raised when file content exceeds the maximum allowed token count."""

    def __init__(self, token_count: int, max_tokens: int) -> None:
        super().__init__(
            f"File content ({token_count} tokens) exceeds maximum allowed tokens ({max_tokens}). "
            "Use offset and limit parameters to read specific portions of the file, "
            "or search for specific content instead of reading the whole file."
        )
        self.token_count = token_count
        self.max_tokens = max_tokens


class _TokenBudget:
    """Tracks cumulative token spend against a fixed budget for progressive extraction."""

    def __init__(self, max_tokens: int) -> None:
        self.max_tokens = max_tokens
        self.spent = 0

    def can_fit(self, tokens: int) -> bool:
        return self.spent + tokens <= self.max_tokens

    def spend(self, tokens: int) -> None:
        self.spent += tokens

    @property
    def exhausted(self) -> bool:
        return self.spent >= self.max_tokens


def _is_remote_posix_cwd(work_dir: str) -> bool:
    """远端工作区（模型 B）判定：cwd 指向 Linux 载体上的 POSIX 路径。

    两个信号任一命中即为远端：
    - ``get_cwd_remote()``：宿主装配时显式打标（``init_cwd(remote=True)``）；
    - Windows 宿主 + 以 ``/`` 开头的 cwd：本地 cwd 必为盘符 / UNC 路径，
      POSIX cwd 只能来自远端 Linux 沙箱。与 ``cwd._resolve`` / BashTool 的
      ``_skip_host_isdir`` 同款启发式；Linux/macOS 宿主的本地路径同样以
      ``/`` 开头，故必须限定 ``nt``，否则本地路径会被误判成远端。
    """
    if get_cwd_remote():
        return True
    return os.name == "nt" and work_dir.startswith("/") and not work_dir.startswith("//")


def _looks_like_windows_drive_path(expanded: str) -> bool:
    """盘符路径（``C:\\foo`` / ``D:/bar``）与盘符相对形式（``C:foo`` / 裸 ``C:``）。

    均为宿主机专属（Linux 载体无法访问）；后者不带分隔符，漏拦会在远端被
    静默拼成 ``/workspace/C:foo``（评审 #206041151）。
    """
    return len(expanded) >= 2 and expanded[0].isalpha() and expanded[1] == ":"


def _is_unc_path(path_value: str) -> bool:
    return path_value.startswith("\\\\") or path_value.startswith("//")


def _resolve_tool_file_path(operation: SysOperation, file_path: str) -> str:
    """Resolve relative tool paths against the configured sys_operation work_dir.

    Keeps UNC paths unchanged in local (host) mode; remote-sandbox mode rejects
    them as host paths instead. Relative paths are only accepted when the
    operation exposes a work_dir; otherwise the caller must still provide an
    absolute path.
    """
    expanded = os.path.expanduser(file_path)
    work_dir = get_cwd()
    remote_cwd = _is_remote_posix_cwd(work_dir)
    # 第二道防线（远端工作区）：盘符路径（含盘符相对形式 C:foo / 裸 C:，
    # 评审 #206041151）与 UNC 路径（\\server\share / //server/share）都指向
    # 宿主机文件系统，原样转发给 Linux 载体只会得到失配的 sandbox_path，
    # 或被载体当普通文件名静默错位（评审 #205928846：\ 在 Linux 侧不是
    # 分隔符）。在此响亮报错并指路沙箱内路径，而不是透传。
    if remote_cwd and (_looks_like_windows_drive_path(expanded) or _is_unc_path(expanded)):
        raise ValueError(
            f"远端沙箱工作区模式下不能访问宿主机路径 {expanded}："
            f"请使用沙箱内路径（{work_dir} 下的相对路径或 POSIX 绝对路径）"
        )
    if expanded.startswith("\\\\") or expanded.startswith("//") or os.path.isabs(expanded):
        return expanded
    # 远端工作区（E2B/WSL 沙箱）：POSIX 绝对路径（如 /workspace/test.txt）在 Windows
    # 上 ``os.path.isabs`` 返回 False（它要求盘符），会被误当相对路径拼成
    # ``C:\\workspace\\test.txt``。这类路径应原样交给沙箱（Linux）侧，不做 Windows
    # 路径解析。
    if expanded.startswith("/"):
        return expanded

    if remote_cwd:
        # cwd 基路径同款保护：Windows 宿主上 ``Path("/workspace").resolve()`` 会
        # 补上当前盘符（→ C:\workspace），相对路径随之被拼成宿主机路径转发给
        # Linux 载体（write_file("hwj.txt") → upload?sandbox_path=C:\workspace\hwj.txt）。
        # 远端语义下改用 posixpath 拼接，保证字节级沙箱路径；normpath 折叠 ./..
        # 与本地 ``Path.resolve()`` 的规范化职责对等（不做物理 symlink 解析——
        # 载体侧文件系统才是权威）。反斜杠先归一化为 /：posixpath 不把 ``\``
        # 当分隔符，Windows 宿主上模型常给出 ``sub\a.txt``，不归一化会在载体
        # 侧得到名为 ``sub\a.txt`` 的单层文件（评审 #205881333）。
        return posixpath.normpath(posixpath.join(work_dir, expanded.replace("\\", "/")))
    return str((pathlib.Path(work_dir).expanduser().resolve() / expanded).resolve())


class ReadFileTool(Tool):
    MAX_LINES_TO_READ: int = 2000
    MAX_SIZE_BYTES: int = 256 * 1024   # 256 KB
    MAX_TOKENS: int = 25_000
    PDF_MAX_PAGES_PER_READ: int = 20
    PDF_AT_MENTION_INLINE_THRESHOLD: int = 100
    MAX_OFFICE_DOC_SIZE_BYTES: int = 10 * 1024 * 1024  # 10 MB - ZIP containers with media
    # Overridable per subclass / instance: inline-image budget for native multimodal.
    READ_IMAGE_MAX_BYTES: int = READ_IMAGE_MAX_BYTES
    READ_IMAGE_MAX_DIMENSION: int = READ_IMAGE_MAX_DIMENSION
    _IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".tif", ".tiff"}

    def __init__(
        self,
        operation: SysOperation,
        language: str = "cn",
        agent_id: Optional[str] = None,
        enable_image_multimodal: bool = True,
        image_multimodal_resolver: Optional[Callable[[], bool]] = None,
    ):
        super().__init__(
            build_tool_card(
                "read_file",
                "ReadFileTool",
                language,
                agent_id=agent_id,
                options=ToolCardBuildOptions(parallel_safe=True),
            )
        )
        self.operation = operation
        self.enable_image_multimodal = enable_image_multimodal
        # 运行时动态判定（如按当前主模型能力）：切模型后 read_file 行为跟随，
        # init 时的 enable_image_multimodal 只作为 resolver 缺失/失败时的回退值。
        self._image_multimodal_resolver = image_multimodal_resolver

    def _image_multimodal_enabled(self) -> bool:
        """Resolve native inline at call time so model switches are honored."""

        resolver = self._image_multimodal_resolver
        if resolver is None:
            return self.enable_image_multimodal
        try:
            return bool(resolver())
        except Exception as exc:
            logger.debug(
                "image multimodal resolver failed, falling back to init flag: %s", exc
            )
            return self.enable_image_multimodal

    # ------------------------------------------------------------------
    # File-type predicates
    # ------------------------------------------------------------------

    @staticmethod
    def _is_pdf(file_path: str) -> bool:
        return file_path.lower().endswith(".pdf")

    @staticmethod
    def _is_notebook(file_path: str) -> bool:
        return file_path.lower().endswith(".ipynb")

    @classmethod
    def _is_image(cls, file_path: str) -> bool:
        _, ext = os.path.splitext(file_path.lower())
        return ext in cls._IMAGE_EXTENSIONS

    @staticmethod
    def _is_office_doc(file_path: str) -> bool:
        _, ext = os.path.splitext(file_path.lower())
        return ext in _OFFICE_DOC_EXTENSIONS

    @classmethod
    def _is_binary_check_exempt(cls, file_path: str) -> bool:
        """File types handled by dedicated readers, exempt from the binary-file guard."""
        return (
            cls._is_pdf(file_path)
            or cls._is_notebook(file_path)
            or cls._is_image(file_path)
            or cls._is_office_doc(file_path)
        )

    @staticmethod
    def _is_pdf_supported(model_name: str) -> bool:
        """Returns False for claude-3-haiku variants, which cannot process inline PDFs."""
        return "claude-3-haiku" not in model_name.lower()

    @staticmethod
    def _is_blocked_device(file_path: str) -> bool:
        if file_path in _BLOCKED_DEVICE_PATHS:
            return True
        # Linux /proc/<pid>/fd/0-2 aliases for stdio
        if file_path.startswith("/proc/") and file_path.endswith(("/fd/0", "/fd/1", "/fd/2")):
            return True
        return False

    @staticmethod
    def _is_binary(file_path: str) -> bool:
        _, ext = os.path.splitext(file_path.lower())
        return ext in _BINARY_EXTENSIONS

    # ------------------------------------------------------------------
    # PDF page range parsing
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_pdf_page_range(pages: Optional[str], total_pages: int) -> Optional[Tuple[int, int]]:
        """Parse a PDF page range string into an inclusive (start, end) pair.

        Accepts formats: "3", "1-5", "10-", "-5".
        Returns None when the range string is malformed or yields an empty range.
        """
        if not pages:
            return (1, total_pages) if total_pages > 0 else None
        raw = pages.strip()
        try:
            if "-" not in raw:
                page = int(raw)
                if page < 1:
                    return None
                clamped = min(total_pages, page)
                return (clamped, clamped)
            start_text, end_text = raw.split("-", 1)
            start = int(start_text) if start_text else 1
            end = int(end_text) if end_text else total_pages
            start = max(1, start)
            end = min(total_pages, end)
            if start > end:
                return None
            return (start, end)
        except (ValueError, TypeError):
            return None

    # ------------------------------------------------------------------
    # Capability flags
    # ------------------------------------------------------------------

    @staticmethod
    def is_read_only() -> bool:
        return True

    @staticmethod
    def is_concurrency_safe() -> bool:
        return True

    @staticmethod
    def check_permissions() -> str:
        return "allow"

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _resolve_model_name(kwargs: Dict[str, Any]) -> str:
        return str(
            kwargs.get("model")
            or kwargs.get("model_name")
            or kwargs.get("llm_model")
            or ""
        )

    @staticmethod
    def _cat_n(text: str) -> str:
        """Format text with cat-style 1-indexed line numbers."""
        if text == "":
            return ""
        lines = text.splitlines()
        return "\n".join(f"{idx:>6}\t{line}" for idx, line in enumerate(lines, 1))

    def _estimate_tokens(self, text: str) -> int:
        """Rough token estimate: ~4 UTF-8 characters per token."""
        return max(1, len(text) // 4)

    @staticmethod
    def _raw_line_count(text: str) -> int:
        return len(text.splitlines()) if text else 0

    def _is_text_read_for_edit(self, file_path: str) -> bool:
        # Office docs are included: read_file extracts text, and write_file /
        # edit_file rewrite via dedicated Office writers (not raw UTF-8).
        return (
            not self._is_image(file_path)
            and not self._is_pdf(file_path)
            and not file_path.lower().endswith(".ipynb")
        )

    def _is_plain_text_candidate(self, file_path: str) -> bool:
        return (
            self._is_text_read_for_edit(file_path)
            and not self._is_binary(file_path)
        )

    async def _read_raw_text_for_edit_state(self, file_path: str) -> Optional[_RawTextState]:
        """Read raw text content for EditFileTool stale-write checks."""
        try:
            if self._is_office_doc(file_path):
                normalized = (await _read_office_plain_text_async(file_path)).replace("\r\n", "\n")
                return _RawTextState(content=normalized, line_count=self._raw_line_count(normalized))
            res = await self.operation.fs().read_file(file_path)
            if res.code != StatusCode.SUCCESS.code:
                return None
            content = res.data.content if res.data else ""
            if isinstance(content, bytes):
                content = content.decode("utf-8", errors="replace")
            normalized = str(content).replace("\r\n", "\n")
            return _RawTextState(content=normalized, line_count=self._raw_line_count(normalized))
        except Exception:
            return None

    async def _record_read_state(
            self,
            file_path: str,
            record: _ReadStateRecord,
    ) -> None:
        # 沙箱模式下本地 os.stat 会失败，mtime_ns 为 0；仍需注册，否则
        # EditFileTool 的预读校验会因为找不到 read_state 而拒绝编辑。
        if not self._is_text_read_for_edit(file_path):
            return

        # ---- Cumulative coverage tracking for WriteFileTool ----
        # WriteFileTool performs a full-file overwrite, so it must refuse to write
        # unless the agent has actually seen every line of the file. A single
        # partial read (offset/limit) only saw a window, so historically it was
        # rejected — but large files can ONLY be read in partial windows
        # (MAX_LINES_TO_READ / MAX_TOKENS), which made them permanently
        # unwritable (read partial -> write rejected -> read partial -> loop).
        #
        # Resolution: track the union of every line interval the agent has read.
        # When the union covers [1, total_lines], the file is "logically fully
        # read" and write is allowed. Intervals merge across reads, so an agent
        # that reads head -> tail -> middle ends up fully covered once the gap is
        # filled — yet any still-unread range keeps the overwrite blocked,
        # preventing data loss from overwriting unseen content.
        existing = _FILE_READ_REGISTRY.get(file_path)

        # Stale check: if the file changed externally since the last read, the
        # accumulated coverage is no longer valid — reset and recompute total.
        if existing is not None and (
            existing.mtime_ns != record.mtime_ns or existing.size_bytes != record.size_bytes
        ):
            existing = None

        # total_lines: cached on first read (or after a stale reset). Counting
        # reads the whole file once (content stays out of the agent context);
        # the cost is paid only once per file per modification.
        total_lines = existing.total_lines if (existing and existing.total_lines) else 0
        raw_state = None
        if not total_lines:
            raw_state = await self._read_raw_text_for_edit_state(file_path)
            total_lines = raw_state.line_count if raw_state else 0

        # Map this read to a 1-indexed closed interval [start_line, end_line].
        # offset is 0-based lines-skipped, so the first line returned is line
        # (offset + 1); end is offset + line_count. A zero-row read (e.g. offset
        # past EOF) is skipped — it contributes no coverage.
        start_line = max(1, record.offset + 1)
        end_line = start_line + max(0, record.line_count) - 1
        read_ranges = list(existing.read_ranges) if (existing and existing.read_ranges) else []
        if record.line_count > 0:
            read_ranges = _merge_range(read_ranges, (start_line, end_line))

        is_logically_complete = (
            total_lines == 0 or _ranges_cover(read_ranges, 1, total_lines)
        )

        # Full-file content snapshot for stale re-check: only keep it once the
        # whole file has been covered (segmented reads leave content=None, so
        # stale re-check falls back to mtime/size only — same as today).
        if is_logically_complete and raw_state is None:
            raw_state = await self._read_raw_text_for_edit_state(file_path)

        _FILE_READ_REGISTRY[file_path] = _FileReadState(
            mtime_ns=record.mtime_ns,
            size_bytes=record.size_bytes,
            is_partial=record.is_partial,
            content=raw_state.content if raw_state else None,
            total_lines=total_lines,
            read_ranges=read_ranges,
        )

    # ------------------------------------------------------------------
    # Per-type readers
    # ------------------------------------------------------------------

    async def _read_text(self, file_path: str, offset: int, limit: int, apply_size_cap: bool = True) -> str:
        """Read `limit` lines starting after skipping `offset` lines (0-based skip).

        apply_size_cap: apply MAX_SIZE_BYTES check only when reading without an explicit
        user-supplied limit (mirrors TS: maxSizeBytes is passed only when limit is None).
        """
        start = max(0, offset) + 1    # convert 0-based skip to 1-indexed start line
        end = start + max(0, limit) - 1
        res = await self.operation.fs().read_file(file_path, line_range=(start, end))
        if res.code != StatusCode.SUCCESS.code:
            raise RuntimeError(res.message)
        content = res.data.content or ""
        if isinstance(content, bytes):
            content = content.decode("utf-8", errors="replace")

        if apply_size_cap:
            byte_len = len(content.encode("utf-8", errors="replace"))
            if byte_len > self.MAX_SIZE_BYTES:
                raise RuntimeError(
                    f"File content ({byte_len // 1024} KB) exceeds maximum allowed size "
                    f"({self.MAX_SIZE_BYTES // 1024} KB). "
                    "Use offset and limit parameters to read specific portions of the file."
                )

        tokens = self._estimate_tokens(content)
        if tokens > self.MAX_TOKENS:
            raise MaxFileReadTokenExceededError(tokens, self.MAX_TOKENS)

        rendered = self._cat_n(content)

        # Empty file or offset beyond end-of-file: return an explicit warning string.
        if not content.strip():
            if offset == 0:
                return "Warning: the file exists but the contents are empty."
            else:
                return (
                    f"Warning: the file exists but is shorter than "
                    f"the provided offset ({offset}). "
                    f"The file has {len(content.splitlines())} lines."
                )

        return rendered

    # ------------------------------------------------------------------
    # Office document readers (.docx / .xlsx / .pptx)
    # ------------------------------------------------------------------

    async def _read_office_doc(self, file_path: str) -> str:
        """Dispatch Office documents to the appropriate parser and return cat-n text."""
        ext = os.path.splitext(file_path.lower())[1]

        # Pre-parse size check to avoid loading oversized ZIP containers into memory.
        if not _is_unc_path(file_path):
            try:
                byte_len = os.stat(file_path).st_size
                if byte_len > self.MAX_OFFICE_DOC_SIZE_BYTES:
                    raise RuntimeError(
                        f"Office document '{os.path.basename(file_path)}' ({byte_len // 1024 // 1024} MB) "
                        f"exceeds the maximum allowed size ({self.MAX_OFFICE_DOC_SIZE_BYTES // 1024 // 1024} MB). "
                        "Office documents are parsed in their entirety and cannot be read in portions. "
                        "Consider splitting the document or converting to a smaller format."
                    )
            except OSError:
                pass

        try:
            # 嵌入图片提示按当前模型能力选路：原生多模态开 → read_file 读图；关 → VQA。
            native_multimodal = self._image_multimodal_enabled()
            if ext == ".docx":
                content = await asyncio.to_thread(self._read_docx, file_path, native_multimodal)
            elif ext == ".xlsx":
                content = await asyncio.to_thread(self._read_xlsx, file_path, native_multimodal)
            elif ext == ".pptx":
                content = await asyncio.to_thread(self._read_pptx, file_path, native_multimodal)
            elif ext in (".doc", ".xls", ".ppt"):
                raise RuntimeError(
                    f"Legacy Office format '{ext}' is not supported. "
                    f"Please convert to the modern format ({ext}x) and try again."
                )
            else:
                raise RuntimeError(f"Unsupported Office document format: {ext}")
        except ImportError as exc:
            pkg_map = {".docx": "python-docx", ".xlsx": "openpyxl", ".pptx": "python-pptx"}
            pkg_name = pkg_map.get(ext, exc.name or "unknown")
            raise RuntimeError(
                f"Reading '{ext}' files requires the '{pkg_name}' package. "
                f"Install with: pip install {pkg_name}"
            ) from exc
        except RuntimeError:
            raise
        except Exception as exc:
            raise RuntimeError(
                f"Cannot read Office document '{os.path.basename(file_path)}': "
                "the file is not a valid Office (binary) document or is corrupt. "
                f"Details: {exc}"
            ) from exc

        tokens = self._estimate_tokens(content)
        if tokens > self.MAX_TOKENS:
            raise MaxFileReadTokenExceededError(tokens, self.MAX_TOKENS)

        if not content.strip():
            return "Warning: the document exists but the contents are empty."

        return self._cat_n(content)

    @staticmethod
    def _read_docx(file_path: str, native_multimodal: bool = False) -> str:
        # 展示层追加嵌入图片提示；底层 _read_docx_text 保持纯提取（写回路径复用）
        return _read_docx_text(file_path) + _embedded_images_hint(
            file_path, "word/media/", "Word 文档", native_multimodal=native_multimodal
        )

    @staticmethod
    def _read_xlsx(file_path: str, native_multimodal: bool = False) -> str:
        return _read_xlsx_text(file_path) + _embedded_images_hint(
            file_path, "xl/media/", "Excel 工作簿", native_multimodal=native_multimodal
        )

    @staticmethod
    def _read_pptx(file_path: str, native_multimodal: bool = False) -> str:
        return _read_pptx_text(file_path) + _pptx_embedded_images_hint(
            file_path, native_multimodal=native_multimodal
        )

    async def _read_notebook(self, file_path: str) -> str:
        res = await self.operation.fs().read_file(file_path)
        if res.code != StatusCode.SUCCESS.code:
            raise RuntimeError(res.message)
        raw_text = res.data.content or ""
        if isinstance(raw_text, bytes):
            raw_text = raw_text.decode("utf-8", errors="replace")

        byte_len = len(raw_text.encode("utf-8", errors="replace"))
        if byte_len > self.MAX_SIZE_BYTES:
            raise RuntimeError(
                f"Notebook content ({byte_len // 1024} KB) exceeds maximum allowed size "
                f"({self.MAX_SIZE_BYTES // 1024} KB). "
                "Use Bash with jq to inspect specific cells:\n"
                f"  cat \"{file_path}\" | jq '.cells[:20]'        # First 20 cells\n"
                f"  cat \"{file_path}\" | jq '.cells | length'    # Count total cells"
            )

        notebook = json.loads(raw_text)
        cells = notebook.get("cells", [])
        budget = _TokenBudget(self.MAX_TOKENS)
        blocks = []
        extracted_count = 0
        for idx, cell in enumerate(cells, 1):
            cell_type = cell.get("cell_type", "unknown")
            source = "".join(cell.get("source", []))
            cell_lines = [f"## Cell {idx} [{cell_type}]"]
            if source:
                cell_lines.append(source.rstrip("\n"))
            outputs = cell.get("outputs") or []
            if outputs:
                cell_lines.append("### Outputs")
            for out in outputs:
                text = ""
                if "text" in out:
                    text = "".join(out.get("text", []))
                elif "data" in out and isinstance(out["data"], dict):
                    txt = out["data"].get("text/plain")
                    if isinstance(txt, list):
                        text = "".join(txt)
                    elif isinstance(txt, str):
                        text = txt
                elif "ename" in out and "evalue" in out:
                    text = f"{out.get('ename')}: {out.get('evalue')}"
                if text:
                    cell_lines.append(text.rstrip("\n"))

            cell_text = "\n".join(cell_lines)
            cell_tokens = self._estimate_tokens(cell_text)
            if extracted_count > 0 and not budget.can_fit(cell_tokens):
                blocks.append(
                    f"… (truncated — {extracted_count}/{len(cells)} cells extracted, "
                    f"{self.MAX_TOKENS}-token budget reached)"
                )
                break
            budget.spend(cell_tokens)
            blocks.append(cell_text)
            extracted_count += 1
        return "\n".join(blocks).strip()

    async def _read_pdf(self, file_path: str, pages: Optional[str]) -> str:
        res = await self.operation.fs().read_file(file_path, mode="bytes")
        if res.code != StatusCode.SUCCESS.code:
            raise RuntimeError(res.message)
        content = res.data.content or b""
        if not isinstance(content, bytes):
            raise RuntimeError("PDF content is not bytes")
        # 嵌入图片提示按当前模型能力选路（与 _read_image / office doc 同一开关）。
        native_multimodal = self._image_multimodal_enabled()

        def _extract_sync() -> str:
            with pdfplumber.open(io.BytesIO(content)) as pdf:
                total_pages = len(pdf.pages)

                # Require pages param when document is too long to inline safely.
                if not pages and total_pages > self.PDF_AT_MENTION_INLINE_THRESHOLD:
                    raise RuntimeError(
                        f"This PDF has {total_pages} pages, which is too many to read at once. "
                        f"Use the pages parameter to specify a range (e.g., pages='1-10'). "
                        f"Maximum {self.PDF_MAX_PAGES_PER_READ} pages per request."
                    )

                result = self._parse_pdf_page_range(pages, total_pages)
                if result is None:
                    raise RuntimeError(f"Invalid or empty PDF page range: '{pages}'")
                start, end = result

                page_count = end - start + 1
                if page_count > self.PDF_MAX_PAGES_PER_READ:
                    raise RuntimeError(
                        f"Requested {page_count} pages exceeds the maximum of "
                        f"{self.PDF_MAX_PAGES_PER_READ} pages per read. "
                        "Narrow the pages parameter range."
                    )

                budget = _TokenBudget(self.MAX_TOKENS)
                parts = []
                extracted_count = 0
                for page_no in range(start, end + 1):
                    page_text = pdf.pages[page_no - 1].extract_text() or ""
                    page_block = f"## Page {page_no}\n{page_text}".rstrip()
                    page_tokens = self._estimate_tokens(page_block)
                    if extracted_count > 0 and not budget.can_fit(page_tokens):
                        parts.append(
                            f"… (truncated — {extracted_count}/{page_count} pages extracted, "
                            f"{self.MAX_TOKENS}-token budget reached)"
                        )
                        break
                    budget.spend(page_tokens)
                    parts.append(page_block)
                    extracted_count += 1

                # Report embedded images within the READ RANGE only: page.images
                # parses the full page layout, so enumerating every page of a
                # long document (or re-enumerating on each range read) is a
                # measurable cost. The model only sees the extracted range, so
                # the hint is scoped to it as well.
                # Best-effort: a single corrupt page must not fail the whole text read.
                from pdfplumber.utils.exceptions import PdfminerException

                page_image_counts: list[tuple[int, int]] = []
                for page_no in range(start, end + 1):
                    try:
                        count = len(pdf.pages[page_no - 1].images)
                    except (
                        PdfminerException,
                        ValueError,
                        TypeError,
                        KeyError,
                        IndexError,
                        AttributeError,
                    ) as exc:
                        # 损坏页的图片枚举按页降级，不影响文本读取。pdfplumber 把底层
                        # pdfminer 的解析错误包装为 PdfminerException（它并不继承
                        # pdfminer.PDFException，两者无继承关系，不能混用）。
                        logger.debug("Failed to enumerate images on PDF page %s: %s", page_no, exc)
                        continue
                    if count > 0:
                        page_image_counts.append((page_no, count))
                total_images = sum(count for _, count in page_image_counts)
                if total_images > 0:
                    distribution = "、".join(f"第 {page_no} 页 {count} 张" for page_no, count in page_image_counts)
                    scope = (
                        "该PDF"
                        if start == 1 and end == len(pdf.pages)
                        else f"本次读取范围（第 {start}-{end} 页）"
                    )
                    if native_multimodal:
                        parts.append(
                            f"\n\n[{scope}包含 {total_images} 张嵌入图片（{distribution}）。"
                        f"如需理解图片内容，请先用 Python 提取"
                        f"（pdfplumber 或 PyMuPDF 均可），"
                        f"然后用 read_file 读取提取出的图片文件，"
                        f"像素会作为图像内容直接进入你的上下文。]"
                        )
                    else:
                        parts.append(
                            f"\n\n[{scope}包含 {total_images} 张嵌入图片（{distribution}）。"
                        f"如需理解图片内容，请先用 Python 提取"
                        f"（pdfplumber 或 PyMuPDF 均可），"
                        f"然后调用 visual_question_answering 工具识别。]"
                        )
                return "\n\n".join(parts).strip()

        return await asyncio.to_thread(_extract_sync)

    @staticmethod
    def _image_text_only_result(
        file_path: str,
        mime_type: str,
        raw: bytes,
        dimensions: Optional[str],
        *,
        note: str,
    ) -> Dict[str, Any]:
        """Describe an image without attaching pixels (metadata-only read)."""

        parts = [
            f"Image file read: {file_path}",
            f"format: {mime_type.partition('/')[2] or 'png'}",
            f"size_bytes: {len(raw)}",
        ]
        if dimensions:
            parts.append(f"dimensions: {dimensions}")
        parts.append(note)
        parts.append(
            "If a vision tool is configured, call image_ocr or visual_question_answering with this file path."
        )
        return {
            "content": "\n".join(parts),
            "multimodal": [],
        }

    @classmethod
    def _prepare_image_read_result(
        cls,
        file_path: str,
        raw: bytes,
        *,
        enable_image_multimodal: bool,
        max_bytes: int,
        max_dimension: int,
    ) -> Dict[str, Any]:
        """CPU-bound image prepare (PIL / shrink / base64); safe to run in a worker thread."""
        from openjiuwen.harness.tools.multimodal.image_shrink import (
            detect_mime_type,
            shrink_image_bytes,
        )

        _, ext = os.path.splitext(file_path.lower())
        # The payload wins over the suffix: a `.png`-named BMP must not be sent
        # as image/png, or the provider rejects the request as malformed.
        mime_type = detect_mime_type(raw, ext)
        dimensions: str | None = None

        try:
            from PIL import Image
        except ImportError as exc:
            logger.debug(
                "Pillow is unavailable for image metadata extraction (%s): %s",
                file_path,
                exc,
            )
        else:
            try:
                with Image.open(io.BytesIO(raw)) as img:
                    dimensions = f"{img.width}x{img.height}"
            except (OSError, ValueError) as exc:
                logger.debug("Failed to parse image metadata (%s): %s", file_path, exc)

        # 先判定本次调用是否需要像素，再决定是否走缩小：模型不支持原生看图时
        # 装像素没有意义，白缩一次会浪费 CPU / 内存（缩放在下面单独执行）。
        if not enable_image_multimodal:
            return cls._image_text_only_result(
                file_path,
                mime_type,
                raw,
                dimensions,
                note=(
                    "Image bytes are not attached because read_file native image "
                    "multimodal input is disabled."
                ),
            )

        # 与用户上传共用同一条缩小链路：够小原样送出，超限才按质量从高到低逐档压缩。
        fitted = shrink_image_bytes(
            raw,
            mime_type,
            max_bytes=max_bytes,
            max_dimension=max_dimension,
        )
        if fitted is None:
            # 预算内无法编码时绝不能退回原始字节：那会把未受预算约束的
            # payload base64 后塞进上下文（正是 review 指出的问题）。
            logger.debug(
                "Image payload cannot be fitted within the read_file budget: %s",
                file_path,
            )
            return cls._image_text_only_result(
                file_path,
                mime_type,
                raw,
                dimensions,
                note=(
                    "Image bytes are not attached because the image could not be "
                    "decoded and encoded within the read_file image budget."
                ),
            )
        resized, mime_type = fitted
        image_type = mime_type.partition("/")[2] or "png"

        parts = [
            f"Image file read: {file_path}",
            f"format: {image_type}",
            f"size_bytes: {len(raw)}",
            f"transmitted_size_bytes: {len(resized)}",
        ]
        if dimensions:
            parts.append(f"dimensions: {dimensions}")

        encoded = base64.b64encode(resized).decode("ascii")
        data_url = f"data:{mime_type};base64,{encoded}"
        parts.append(
            "Image bytes are attached as multimodal input and omitted from this tool result."
        )
        return {
            "content": "\n".join(parts),
            "multimodal": [
                {
                    "type": "image",
                    "source": "read_file",
                    "source_path": file_path,
                    "mime_type": mime_type,
                    "data_url": data_url,
                }
            ],
        }

    async def _read_image(self, file_path: str, model_name: str) -> Dict[str, Any]:
        del model_name  # kept for call-site compatibility; prepare path does not use it
        res = await self.operation.fs().read_file(file_path, mode="bytes")
        if res.code != StatusCode.SUCCESS.code:
            raise RuntimeError(res.message)
        raw = res.data.content or b""
        if not isinstance(raw, bytes):
            raise RuntimeError("Image content is not bytes")
        if not raw:
            raise RuntimeError(f"Image file is empty: {file_path}")

        # Resolve multimodal policy on the event loop (may touch context/config),
        # then offload PIL/shrink/base64 so the loop can still serve /health.
        enable_image_multimodal = self._image_multimodal_enabled()
        async with _get_read_image_cpu_semaphore():
            return await asyncio.to_thread(
                self._prepare_image_read_result,
                file_path,
                raw,
                enable_image_multimodal=enable_image_multimodal,
                max_bytes=self.READ_IMAGE_MAX_BYTES,
                max_dimension=self.READ_IMAGE_MAX_DIMENSION,
            )

    # ------------------------------------------------------------------
    # invoke / stream
    # ------------------------------------------------------------------

    async def invoke(self, inputs: Dict[str, Any], **kwargs) -> ToolOutput:
        file_path = inputs.get("file_path")
        if not file_path:
            return ToolOutput(success=False, error="file_path is required")

        try:
            file_path = _resolve_tool_file_path(self.operation, file_path)
        except ValueError as exc:
            return ToolOutput(success=False, error=str(exc))

        # Blocked device paths — would hang or produce infinite output (errorCode 9).
        if self._is_blocked_device(file_path):
            return ToolOutput(
                success=False,
                error=f"Reading device file '{file_path}' is not allowed.",
            )

        # Binary files are not readable as text (errorCode 4); PDF, notebooks, and images are exempt.
        if (
            not self._is_binary_check_exempt(file_path)
            and not self._is_plain_text_candidate(file_path)
        ):
            return ToolOutput(
                success=False,
                error=f"Binary files cannot be read as text: '{os.path.basename(file_path)}'.",
            )

        pages: Optional[str] = inputs.get("pages")

        # Validate pages format and range size before any I/O (errorCode 7 / 8).
        if pages is not None and self._is_pdf(file_path):
            # Format check: parse against sys.maxsize to detect structural errors.
            parsed = self._parse_pdf_page_range(pages, sys.maxsize)
            if parsed is None:
                return ToolOutput(
                    success=False,
                    error=f"Invalid PDF page range format: '{pages}'. "
                          "Use formats like '3', '1-5', or '10-20'. Pages are 1-indexed.",
                )
            # Open-ended ranges (e.g. "10-") resolve end to sys.maxsize at parse time,
            # which means we cannot bound the size — reject them upfront (errorCode 8).
            start_pg, end_pg = parsed
            if end_pg >= sys.maxsize or (end_pg - start_pg + 1) > self.PDF_MAX_PAGES_PER_READ:
                return ToolOutput(
                    success=False,
                    error=f"Page range '{pages}' exceeds the maximum of "
                          f"{self.PDF_MAX_PAGES_PER_READ} pages per request. "
                          "Please use a smaller or fully-bounded range (e.g. '1-20').",
                )

        offset: int = int(inputs.get("offset", 0))
        raw_limit = inputs.get("limit")
        user_supplied_limit: bool = raw_limit is not None
        limit: int = (
            min(int(raw_limit), self.MAX_LINES_TO_READ)
            if user_supplied_limit
            else self.MAX_LINES_TO_READ
        )
        model_name: str = self._resolve_model_name(kwargs)

        mtime_ns: int = 0
        size_bytes: int = 0
        try:
            _st = os.stat(file_path)
            mtime_ns = _st.st_mtime_ns
            size_bytes = _st.st_size
        except OSError:
            pass

        needs_size_check = (
            self._is_plain_text_candidate(file_path)
            and not self._is_office_doc(file_path)
            and not user_supplied_limit
        )
        if needs_size_check and size_bytes > self.MAX_SIZE_BYTES:
            return ToolOutput(
                success=False,
                error=(
                    f"File content ({size_bytes / 1024:.1f}KB) exceeds maximum allowed size "
                    f"({self.MAX_SIZE_BYTES // 1024}KB). "
                    "Use offset and limit parameters to read specific portions of the file, "
                    "or search for specific content instead of reading the whole file."
                ),
            )

        try:
            if self._is_pdf(file_path):
                rendered = await self._read_pdf(file_path, pages)
            elif self._is_notebook(file_path):
                rendered = await self._read_notebook(file_path)
            elif self._is_image(file_path):
                rendered = await self._read_image(file_path, model_name)
            elif self._is_office_doc(file_path):
                rendered = await self._read_office_doc(file_path)
            else:
                # MAX_SIZE_BYTES cap only applies when no explicit limit was given
                # (mirrors TS: maxSizeBytes passed only when limit is undefined).
                rendered = await self._read_text(
                    file_path, offset, limit, apply_size_cap=not user_supplied_limit
                )
        except MaxFileReadTokenExceededError as exc:
            return ToolOutput(success=False, error=str(exc))
        except Exception as exc:
            return ToolOutput(success=False, error=str(exc))

        if isinstance(rendered, dict):
            content = str(rendered.get("content", ""))
            result_data = dict(rendered)
        else:
            content = rendered
            result_data = {"content": content}

        line_count = len(content.splitlines()) if content else 0

        # Populate read registry for EditFileTool pre-read validation and
        # WriteFileTool cumulative coverage tracking.
        await self._record_read_state(
            file_path=file_path,
            record=_ReadStateRecord(
                mtime_ns=mtime_ns,
                size_bytes=size_bytes,
                is_partial=user_supplied_limit or offset > 0,
                offset=offset,
                line_count=line_count,
            ),
        )

        return ToolOutput(
            success=True,
            data={
                **result_data,
                "content": content,
                "file_path": file_path,
                "line_count": line_count,
            },
        )

    async def stream(self, inputs: Dict[str, Any], **kwargs) -> AsyncIterator[Any]:
        if False:
            yield None


# Backward-compatible camelCase aliases for legacy callers.
ReadFileTool.isReadOnly = staticmethod(ReadFileTool.is_read_only)
ReadFileTool.isConcurrencySafe = staticmethod(ReadFileTool.is_concurrency_safe)
ReadFileTool.checkPermissions = staticmethod(ReadFileTool.check_permissions)


class WriteFileTool(Tool):
    """Full-file writer with Claude Write-tool style stale-write protection."""

    MAX_FILE_SIZE: int = 1 * 1024 * 1024 * 1024  # 1 GiB
    MAX_CONTENT_SIZE: int = 5 * 1024 * 1024  # 5 MiB — larger files must use bash/shell I/O

    def __init__(self, operation: SysOperation, language: str = "cn", agent_id: Optional[str] = None):
        super().__init__(
            build_tool_card(
                "write_file",
                "WriteFileTool",
                language,
                agent_id=agent_id,
                options=ToolCardBuildOptions(parallel_safe=False),
            )
        )
        self.operation = operation

    @staticmethod
    def _detect_encoding(raw: bytes) -> str:
        return "utf-16-le" if raw[:2] == b"\xff\xfe" else "utf-8"

    def _build_history_path(self, session: Any) -> str:
        base_dir = get_agent_history_root(self.operation)
        agent_id = (
            session.agent_id() if hasattr(session, "agent_id")
            else session.get_agent_id() if hasattr(session, "get_agent_id")
            else None
        ) or "default"
        return os.path.join(
            base_dir, ".agent_history",
            f"file_ops_{agent_id}_{session.get_session_id()}.json",
        )

    async def _read_existing_text(self, file_path: str) -> Tuple[str, str]:
        res = await self.operation.fs().read_file(file_path, mode="bytes")
        if res.code != StatusCode.SUCCESS.code:
            raise OSError(res.message)

        raw = res.data.content if res.data else b""
        if isinstance(raw, str):
            raw = raw.encode("utf-8")

        encoding = self._detect_encoding(raw)
        return raw.decode(encoding, errors="replace"), encoding

    async def invoke(self, inputs: Dict[str, Any], **kwargs) -> ToolOutput:
        path: Optional[str] = inputs.get("file_path")
        content = inputs.get("content")

        if not path:
            return ToolOutput(success=False, error="file_path is required")
        if content is None:
            return ToolOutput(success=False, error="content is required")
        if not isinstance(content, str):
            return ToolOutput(success=False, error="content must be a string")

        content_bytes = len(content.encode("utf-8", errors="replace"))
        if content_bytes > self.MAX_CONTENT_SIZE:
            return ToolOutput(
                success=False,
                error=(
                    f"content is too large ({content_bytes // (1024 * 1024)} MiB) for write_file. "
                    f"Maximum allowed is {self.MAX_CONTENT_SIZE // (1024 * 1024)} MiB. "
                    "Use the bash or powershell tool to write large files instead, e.g.:\n"
                    "  python -c \"open('path', 'w').write('...' * N)\"\n"
                    "  or use shell redirection / a script that writes incrementally."
                ),
            )

        try:
            path = _resolve_tool_file_path(self.operation, path)
        except ValueError as exc:
            return ToolOutput(success=False, error=str(exc))

        is_office = _is_office_doc_path(path)
        if is_office:
            _, office_ext = os.path.splitext(path.lower())
            if office_ext not in _OFFICE_WRITE_EXTENSIONS:
                return ToolOutput(
                    success=False,
                    error=_office_write_unsupported_error(path, "write_file"),
                )

        is_unc = _is_unc_path(path)
        # 沙箱模式（本地 jiuwenbox 与远端载体）：文件在载体侧。远端 POSIX 路径在
        # Windows 宿主上被 os.path 解析成 <盘符>:\...，exists/stat 必然失真；
        # 对齐 EditFileTool 的既有降级——存在性用沙箱 fs 探测，mtime/size 按
        # 不可用处理，pre-read 覆盖守卫照常生效（否则远端文件可不读直接覆盖）。
        in_sandbox = self.operation.mode == OperationMode.SANDBOX

        encoding = "utf-8"
        old_content: Optional[str] = None
        operation_type = "create"

        if not is_unc:
            try:
                if in_sandbox:
                    # 沙箱 fs 探测真实存在性（沙箱内文件宿主上未必可见）。
                    # "不存在"由 provider 以结果码表达（read_file 内部兜底、
                    # 不抛异常）；能抛到这里的是网关/传输级故障——按不存在
                    # 处理会绕过下方 pre-read 覆盖守卫、直接整文件覆盖
                    # （评审 #205582151），必须响亮失败而不是猜。
                    try:
                        _probe = await self.operation.fs().read_file(path, mode="bytes")
                        file_exists = _probe.code == StatusCode.SUCCESS.code
                    except Exception as exc:
                        logger.warning(
                            "[WriteFileTool] sandbox existence probe failed for %s: %s",
                            path,
                            exc,
                        )
                        return ToolOutput(
                            success=False,
                            error=f"Failed to probe file existence in sandbox for '{path}': {exc}",
                        )
                else:
                    file_exists = os.path.exists(path)
                if file_exists:
                    if not in_sandbox and os.path.isdir(path):
                        return ToolOutput(success=False, error=f"Target path is a directory: {path}")

                    stat = None
                    if not in_sandbox:
                        stat = os.stat(path)
                        if stat.st_size > self.MAX_FILE_SIZE:
                            return ToolOutput(
                                success=False,
                                error=(
                                    f"File is too large ({stat.st_size // (1024 ** 3)} GiB). "
                                    "Maximum allowed size is 1 GiB."
                                ),
                            )

                    read_state = _FILE_READ_REGISTRY.get(path)
                    # WriteFileTool overwrites the whole file, so the agent must
                    # have seen every line first — otherwise unread content would
                    # be lost. A single partial read only covered a window, so
                    # require cumulative coverage of the whole file instead.
                    # This unblocks large files (which can only be read in
                    # partial windows) while still refusing to overwrite a file
                    # that was only partially read.
                    ranges = read_state.read_ranges if read_state else None
                    is_logically_complete = (
                        read_state is not None
                        and ranges is not None
                        and (read_state.total_lines == 0 or _ranges_cover(ranges, 1, read_state.total_lines))
                    )
                    if read_state is None or not is_logically_complete:
                        if read_state is None:
                            msg = (
                                "File has not been read yet. "
                                f"Call read_file on '{path}' first before writing to it."
                            )
                        else:
                            # Point the agent at the first unread line so it knows
                            # exactly where to resume — this prevents a blind loop.
                            resume_offset = _first_unread_offset(ranges)
                            # Lines read so far = sum of interval lengths in ranges.
                            lines_read = sum(e - s + 1 for s, e in (ranges or []))
                            msg = (
                                f"File has not been fully read yet. "
                                f"You have read {lines_read} of {read_state.total_lines} lines. "
                                f"Continue with read_file (offset={resume_offset}) "
                                f"until the whole file is covered, then write. "
                                f"A full-file overwrite cannot use partial reads — "
                                f"it would lose the unread content."
                            )
                        return ToolOutput(success=False, error=msg)

                    if is_office:
                        try:
                            old_content = await _read_office_plain_text_async(path)
                        except Exception as exc:
                            return ToolOutput(success=False, error=str(exc))
                        encoding = "utf-8"
                    else:
                        old_content, encoding = await self._read_existing_text(path)
                    old_content_lf = old_content.replace("\r\n", "\n")

                    # 外部修改检测依赖宿主 stat；沙箱模式下 mtime/size 不可用
                    # （ReadFileTool 注册时同样为 0），跳过时间戳比对，信任
                    # registry 内容快照（old_content 刚经沙箱 fs 重读）。
                    stat_changed_since_read = (
                        stat is not None
                        and (
                            read_state.mtime_ns != stat.st_mtime_ns
                            or read_state.size_bytes != stat.st_size
                        )
                    )
                    if not in_sandbox and stat_changed_since_read:
                        content_unchanged = read_state.content is not None and old_content_lf == read_state.content
                        if not content_unchanged:
                            _FILE_READ_REGISTRY.pop(path, None)
                            return ToolOutput(
                                success=False,
                                error=(
                                    "File has been modified since read, either by the user or by a linter. "
                                    "Read it again before attempting to write it."
                                ),
                            )

                    operation_type = "update"
            except OSError as exc:
                return ToolOutput(success=False, error=str(exc))

        if is_office:
            try:
                await _write_office_document_async(path, content)
            except Exception as exc:
                return ToolOutput(success=False, error=str(exc))
        else:
            res = await self.operation.fs().write_file(
                path,
                content,
                prepend_newline=False,
                create_if_not_exist=True,
                encoding=encoding,
            )
            if res.code != StatusCode.SUCCESS.code:
                return ToolOutput(success=False, error=res.message)

        if not is_unc:
            if in_sandbox:
                # 沙箱模式：宿主 stat 不可用，用写入内容直接注册
                # （mtime/size 按 0，与 ReadFileTool 的沙箱注册对齐）。
                # 旧逻辑在 stat 失败时 pop registry，会把 ReadFileTool 刚注册的
                # 读状态弹掉，导致"读 → 写 → 编辑"被强制多一轮重读。
                written_text = content.replace("\r\n", "\n")
                line_count = len(written_text.splitlines()) if written_text else 0
                _FILE_READ_REGISTRY[path] = _FileReadState(
                    mtime_ns=0,
                    size_bytes=0,
                    is_partial=False,
                    content=written_text,
                    total_lines=line_count,
                    read_ranges=[(1, line_count)] if line_count > 0 else [],
                )
            else:
                try:
                    stat_after = os.stat(path)
                    written_text = content.replace("\r\n", "\n")
                    if is_office:
                        try:
                            written_text = (await _read_office_plain_text_async(path)).replace("\r\n", "\n")
                        except Exception as exc:
                            logger.warning(
                                "[WriteFileTool] Failed to read back Office document %s for registry: %s",
                                path, exc,
                            )
                    line_count = len(written_text.splitlines()) if written_text else 0
                    _FILE_READ_REGISTRY[path] = _FileReadState(
                        mtime_ns=stat_after.st_mtime_ns,
                        size_bytes=stat_after.st_size,
                        is_partial=False,
                        content=written_text,
                        total_lines=line_count,
                        read_ranges=[(1, line_count)] if line_count > 0 else [],
                    )
                except OSError:
                    _FILE_READ_REGISTRY.pop(path, None)

        _session = get_current_session()
        if _session is not None:
            _history_path = self._build_history_path(_session)
            await _append_op_history(_history_path, path, "write", old_content, content)

        # Keep pre-read + op history for diff/rollback; omit original_file from
        # ToolOutput so the model is not charged a second full-file copy.
        return ToolOutput(
            success=True,
            data={
                "file_path": path,
                "bytes_written": len(content.encode(encoding, errors="replace")),
                "type": operation_type,
                "created": operation_type == "create",
            }
        )

    async def stream(self, inputs: Dict[str, Any], **kwargs) -> AsyncIterator[Any]:
        pass


class EditFileTool(Tool):
    """Enhanced file edit tool implementing the full Edit tool specification.

    Key behaviours:
    - Pre-read validation: file must be read by ReadFileTool before editing
    - External modification detection: mtime_ns + file-size dual check
    - Uniqueness validation: old_string must match exactly once unless replace_all=True
    - Quote tolerance: automatic straight/curly quote fallback when exact match fails
    - XML desanitization: reverses reserved XML abbreviations (no HTML entity decoding)
    - New file creation: old_string='' + non-existent path creates new file
    - EOL preservation: detects and preserves CRLF vs LF on write
    - Trailing whitespace stripping on new_string lines (skipped for .md / .mdx)
    - File size guard: rejects files > 1 GiB
    - Rejects .ipynb files (use NotebookEdit instead)
    - Rejects old_string == new_string (no-op)
    - UNC path handling: skips local filesystem checks for \\\\server or //server paths
    """

    MAX_FILE_SIZE: int = 1 * 1024 * 1024 * 1024  # 1 GiB
    _MD_EXTENSIONS: frozenset = frozenset({".md", ".mdx"})
    _STRAIGHT_TO_CURLY: dict = str.maketrans({'"': '\u201c', '\u201c': '"', '\u201d': '"',
                                               "'": '\u2018', '\u2018': "'", '\u2019': "'"})

    def __init__(self, operation: SysOperation, language: str = "cn", agent_id: Optional[str] = None):
        super().__init__(
            build_tool_card(
                "edit_file",
                "EditFileTool",
                language,
                agent_id=agent_id,
                options=ToolCardBuildOptions(parallel_safe=False),
            )
        )
        self.operation = operation

    # ------------------------------------------------------------------
    # Static helpers
    # ------------------------------------------------------------------

    _APPLIED_EDIT_SIMILARITY_THRESHOLD: float = 0.6
    _APPLIED_EDIT_SIMILARITY_MAX_CHARS: int = 4000
    _APPLIED_EDIT_MAX_LINE_HINTS: int = 3

    @staticmethod
    def _normalize_for_similarity(value: str) -> str:
        """Drop per-line indentation and blank lines so layout-only diffs do not skew similarity."""
        lines = (line.strip() for line in value.strip().splitlines())
        return "\n".join(line for line in lines if line)

    @classmethod
    def _looks_like_applied_edit(cls, old_clean: str, new_clean: str) -> bool:
        """Guess whether new_string is the post-edit form of old_string.

        A re-sent edit leaves old_string absent while new_string is present, and the
        two texts stay similar. Requiring similarity keeps an unrelated occurrence of
        a generic new_string (``pass``, ``return None``, ...) from being mistaken for
        this edit, which would otherwise make the model skip a change never made.
        Very large blocks skip the check: similarity is quadratic, and skipping only
        drops the hint.
        """
        old_norm = cls._normalize_for_similarity(old_clean)
        new_norm = cls._normalize_for_similarity(new_clean)
        if not old_norm or not new_norm:
            return False
        if max(len(old_norm), len(new_norm)) > cls._APPLIED_EDIT_SIMILARITY_MAX_CHARS:
            return False
        ratio = difflib.SequenceMatcher(None, old_norm, new_norm, autojunk=False).ratio()
        return ratio >= cls._APPLIED_EDIT_SIMILARITY_THRESHOLD

    @classmethod
    def _occurrence_lines(cls, content: str, needle: str) -> Tuple[List[int], int]:
        """Return the first few 1-based line numbers of needle plus its total count."""
        total = content.count(needle)
        lines: List[int] = []
        start = 0
        while len(lines) < cls._APPLIED_EDIT_MAX_LINE_HINTS:
            index = content.find(needle, start)
            if index < 0:
                break
            lines.append(content.count("\n", 0, index) + 1)
            start = index + len(needle)
        return lines, total

    @classmethod
    def _old_string_not_found_error(
        cls,
        file_path: str,
        old_clean: str,
        new_clean: str,
        content_lf: str,
        where: str = "old_string",
    ) -> str:
        """Build the "not found" error, hinting when the edit looks already applied.

        old_string is gone but a similar new_string is present: the edit was most
        likely applied by an earlier call (e.g. the model re-sent a successful edit),
        so say so and ask the model to confirm instead of retrying blindly. The hint
        stays advisory: an unapplied edit must still be reachable by fixing
        old_string. Skip when new_string is empty or a substring of old_string
        (shrinking/deleting edits), where its presence proves nothing. Shared by
        subclasses (e.g. FlashEditFileTool).
        """
        base = f"{where} not found in '{file_path}'"
        # A variant-matched edit is written back with the file's quote style, so a
        # retry's new_string differs byte-for-byte. Compare quote-insensitively;
        # the substitution is 1:1, so offsets and line numbers stay valid.
        new_norm = cls._normalize_quotes(new_clean)
        old_norm = cls._normalize_quotes(old_clean)
        content_norm = cls._normalize_quotes(content_lf)
        new_present_elsewhere = new_norm and new_norm not in old_norm and new_norm in content_norm
        if not new_present_elsewhere or not cls._looks_like_applied_edit(old_clean, new_clean):
            return f"{base}."
        lines, total = cls._occurrence_lines(content_norm, new_norm)
        if total == 1:
            location = f"at line {lines[0]}"
        else:
            hint_lines = ", ".join(str(line_no) for line_no in lines)
            location = f"at {total} places (first lines: {hint_lines})"
        return (
            f"{base}, but new_string already exists {location}. "
            "It looks like this edit was already applied by an earlier call. "
            "Verify with read_file; if the change is missing, correct old_string and retry."
        )

    # Mirrors TS DESANITIZATIONS table in FileEditTool/utils.ts.
    # Claude cannot output certain XML tokens (they're sanitized by the API), so it
    # emits compressed abbreviations that the Edit tool must reverse.
    _DESANITIZATIONS: dict = {
        "<fnr>": "<function_results>",
        "<n>": "<name>",
        "</n>": "</name>",
        "<o>": "<output>",
        "</o>": "</output>",
        "<e>": "<error>",
        "</e>": "</error>",
        "<s>": "<system>",
        "</s>": "</system>",
        "<r>": "<result>",
        "</r>": "</result>",
        "< META_START >": "<META_START>",
        "< META_END >": "<META_END>",
        "< EOT >": "<EOT>",
        "< META >": "<META>",
        "< SOS >": "<SOS>",
        "\n\nH:": "\n\nHuman:",
        "\n\nA:": "\n\nAssistant:",
    }

    @staticmethod
    def _detect_eol(raw: bytes) -> str:
        return "\r\n" if b"\r\n" in raw else "\n"

    @staticmethod
    def _detect_encoding(raw: bytes) -> str:
        return "utf-16-le" if raw[:2] == b"\xff\xfe" else "utf-8"

    @classmethod
    def _desanitize(cls, value: str) -> str:
        # Only reverse the reserved XML abbreviations. Do NOT run html.unescape():
        # decoding &amp; / &quot; / &#39; / &lt; / &gt; would corrupt legitimate literals
        # in source code (e.g. an HTML-escaping helper in a webpage's JavaScript).
        result = value
        for source, target in cls._DESANITIZATIONS.items():
            result = result.replace(source, target)
        return result

    @staticmethod
    def _strip_trailing_whitespace(value: str) -> str:
        parts = value.splitlines(keepends=True)
        if not parts:
            return value.rstrip()

        stripped_parts: List[str] = []
        for part in parts:
            body = part
            line_ending = ""
            if part.endswith("\r\n"):
                body = part[:-2]
                line_ending = "\r\n"
            elif part.endswith(("\n", "\r")):
                body = part[:-1]
                line_ending = part[-1]
            stripped_parts.append(body.rstrip() + line_ending)
        return "".join(stripped_parts)

    @staticmethod
    def _find_similar_paths(file_path: str, max_results: int = 5) -> List[str]:
        directory = os.path.dirname(file_path) or "."
        target_base = os.path.splitext(os.path.basename(file_path))[0].lower()
        try:
            names = os.listdir(directory)
        except OSError:
            return []

        similar: List[str] = []
        for name in names:
            candidate_base = os.path.splitext(name)[0].lower()
            if candidate_base == target_base or target_base in candidate_base or candidate_base in target_base:
                similar.append(os.path.join(directory, name))
            if len(similar) >= max_results:
                break
        return similar

    @staticmethod
    def _normalize_quotes(value: str) -> str:
        return (
            value.replace("\u2018", "'")
            .replace("\u2019", "'")
            .replace("\u201c", '"')
            .replace("\u201d", '"')
        )

    @staticmethod
    def _is_opening_quote_context(chars: List[str], index: int) -> bool:
        if index == 0:
            return True
        return chars[index - 1] in {" ", "\t", "\n", "\r", "(", "[", "{", "\u2014", "\u2013"}

    @classmethod
    def _apply_curly_double_quotes(cls, value: str) -> str:
        chars = list(value)
        result: List[str] = []
        for index, char in enumerate(chars):
            if char == '"':
                result.append("\u201c" if cls._is_opening_quote_context(chars, index) else "\u201d")
            else:
                result.append(char)
        return "".join(result)

    @classmethod
    def _apply_curly_single_quotes(cls, value: str) -> str:
        chars = list(value)
        result: List[str] = []
        for index, char in enumerate(chars):
            if char != "'":
                result.append(char)
                continue
            prev_char = chars[index - 1] if index > 0 else ""
            next_char = chars[index + 1] if index < len(chars) - 1 else ""
            if prev_char.isalpha() and next_char.isalpha():
                result.append("\u2019")
            else:
                result.append("\u2018" if cls._is_opening_quote_context(chars, index) else "\u2019")
        return "".join(result)

    @classmethod
    def _preserve_quote_style(cls, old_str: str, actual_old_str: str, new_str: str) -> str:
        if old_str == actual_old_str:
            return new_str

        result = new_str
        if "\u201c" in actual_old_str or "\u201d" in actual_old_str:
            result = cls._apply_curly_double_quotes(result)
        if "\u2018" in actual_old_str or "\u2019" in actual_old_str:
            result = cls._apply_curly_single_quotes(result)
        return result

    def _try_quote_variants(self, content: str, old_str: str) -> Optional[str]:
        """Return a quote-substituted variant of old_str that matches content, or None."""
        normalized_content = self._normalize_quotes(content)
        normalized_old = self._normalize_quotes(old_str)
        index = normalized_content.find(normalized_old)
        if index == -1:
            return None
        return content[index:index + len(old_str)]

    def _build_history_path(self, session: Any) -> str:
        base_dir = get_agent_history_root(self.operation)
        agent_id = (
            session.agent_id() if hasattr(session, "agent_id")
            else session.get_agent_id() if hasattr(session, "get_agent_id")
            else None
        ) or "default"
        return os.path.join(
            base_dir, ".agent_history",
            f"file_ops_{agent_id}_{session.get_session_id()}.json",
        )

    async def _read_existing_text(self, file_path: str) -> Tuple[str, bytes]:
        res = await self.operation.fs().read_file(file_path, mode="bytes")
        if res.code != StatusCode.SUCCESS.code:
            raise OSError(res.message)

        raw = res.data.content if res.data else b""
        if isinstance(raw, str):
            raw = raw.encode("utf-8")

        encoding = self._detect_encoding(raw)
        return raw.decode(encoding, errors="replace"), raw

    # ------------------------------------------------------------------
    # invoke
    # ------------------------------------------------------------------

    async def invoke(self, inputs: Dict[str, Any], **kwargs) -> ToolOutput:
        """Serialize the complete read-modify-write transaction per file."""
        file_path = inputs.get("file_path")
        if not isinstance(file_path, str) or not file_path.strip():
            return await self._invoke_unlocked(inputs, **kwargs)
        try:
            resolved_path = _resolve_tool_file_path(self.operation, file_path)
        except ValueError:
            return await self._invoke_unlocked(inputs, **kwargs)

        async with _get_file_edit_lock(resolved_path):
            return await self._invoke_unlocked(inputs, **kwargs)

    async def _invoke_unlocked(self, inputs: Dict[str, Any], **kwargs) -> ToolOutput:  # noqa: C901
        file_path: Optional[str] = inputs.get("file_path")
        old_str: str = inputs.get("old_string", "")
        new_str: Optional[str] = inputs.get("new_string")
        replace_all: bool = bool(inputs.get("replace_all", False))

        if not file_path:
            return ToolOutput(success=False, error="file_path is required")
        if new_str is None:
            return ToolOutput(success=False, error="new_string is required")

        try:
            file_path = _resolve_tool_file_path(self.operation, file_path)
        except ValueError as exc:
            return ToolOutput(success=False, error=str(exc))


        # Reject Jupyter notebooks — use NotebookEdit instead.
        if file_path.lower().endswith(".ipynb"):
            return ToolOutput(
                success=False,
                error="Cannot edit .ipynb files with this tool. Use NotebookEdit instead.",
            )

        is_office = _is_office_doc_path(file_path)
        if is_office:
            _, office_ext = os.path.splitext(file_path.lower())
            if office_ext not in _OFFICE_WRITE_EXTENSIONS:
                return ToolOutput(
                    success=False,
                    error=_office_write_unsupported_error(file_path, "edit_file"),
                )

        # Reject no-op edits.
        if old_str == new_str:
            return ToolOutput(
                success=False,
                error="old_string and new_string are identical; no changes would be made.",
            )

        is_unc = _is_unc_path(file_path)
        if is_unc:
            file_exists = True
        elif self.operation.mode == OperationMode.SANDBOX:
            # 沙箱模式下 os.path.exists 只能看到主容器的文件系统，
            # 实际文件在 jiuwenbox sidecar 中。用沙箱 fs 探测真实存在性。
            try:
                _probe = await self.operation.fs().read_file(file_path, mode="bytes")
                file_exists = _probe.code == StatusCode.SUCCESS.code
            except Exception:
                file_exists = False
        else:
            file_exists = os.path.exists(file_path)

        # ---- New file creation (old_string == '') --------------------------------
        if old_str == "":
            if file_exists and not is_unc:
                try:
                    if is_office:
                        existing_content = await _read_office_plain_text_async(file_path)
                    else:
                        existing_content, _ = await self._read_existing_text(file_path)
                except Exception as exc:
                    return ToolOutput(success=False, error=str(exc))
                if existing_content.strip() != "":
                    return ToolOutput(
                        success=False,
                        error="Cannot create new file - file already exists.",
                    )
            if is_office:
                try:
                    await _write_office_document_async(file_path, new_str)
                except Exception as exc:
                    return ToolOutput(success=False, error=f"Create failed: {exc}")
            else:
                write_res = await self.operation.fs().write_file(
                    file_path, new_str, prepend_newline=False, create_if_not_exist=True
                )
                if write_res.code != StatusCode.SUCCESS.code:
                    return ToolOutput(success=False, error=f"Create failed: {write_res.message}")
            # Register the new file as read so subsequent edits don't require a re-read.
            if self.operation.mode == OperationMode.SANDBOX:
                # 沙箱模式：宿主 os.stat 对载体侧路径必然失败，旧逻辑被
                # except OSError: pass 静默吞掉 → 注册丢失，紧随的编辑/覆盖
                # 仍被强制先 read_file。对齐 WriteFileTool 的沙箱注册分支：
                # 直接以写入内容注册（mtime/size 按 0——沙箱下编辑路径的
                # stat 降级同为 (0, 0)，外部修改检测天然对齐）（评审 #205655567）。
                registered = new_str.replace("\r\n", "\n")
                line_count = len(registered.splitlines()) if registered else 0
                _FILE_READ_REGISTRY[file_path] = _FileReadState(
                    mtime_ns=0,
                    size_bytes=0,
                    is_partial=False,
                    content=registered,
                    total_lines=line_count,
                    read_ranges=[(1, line_count)] if line_count > 0 else [],
                )
            else:
                try:
                    _st = os.stat(file_path)
                    registered = new_str.replace("\r\n", "\n")
                    if is_office:
                        try:
                            registered = (await _read_office_plain_text_async(file_path)).replace("\r\n", "\n")
                        except Exception as exc:
                            logger.warning(
                                "[EditFileTool] Failed to read back Office document %s for registry: %s",
                                file_path, exc,
                            )
                    line_count = len(registered.splitlines()) if registered else 0
                    _FILE_READ_REGISTRY[file_path] = _FileReadState(
                        mtime_ns=_st.st_mtime_ns,
                        size_bytes=_st.st_size,
                        is_partial=False,
                        content=registered,
                        total_lines=line_count,
                        read_ranges=[(1, line_count)] if line_count > 0 else [],
                    )
                except OSError:
                    pass
            return ToolOutput(success=True, data={"file_path": file_path, "replacements": 0, "created": True})

        # ---- File must exist for non-empty old_string ----------------------------
        if not file_exists:
            similar = self._find_similar_paths(file_path)
            hint = f" Similar paths: {similar}" if similar else ""
            return ToolOutput(
                success=False,
                error=f"File not found: '{file_path}'.{hint}",
            )

        # ---- File size guard -----------------------------------------------------
        if not is_unc:
            _stat = None
            try:
                _stat = os.stat(file_path)
            except OSError as exc:
                # 沙箱模式下文件在 jiuwenbox sidecar 中，本地 os.stat 会失败。
                # 优雅降级到 (0, 0)，外部修改检测已有 content 比对回退路径。
                if self.operation.mode != OperationMode.SANDBOX:
                    return ToolOutput(success=False, error=str(exc))

            if _stat is not None and _stat.st_size > self.MAX_FILE_SIZE:
                return ToolOutput(
                    success=False,
                    error=(
                        f"File is too large ({_stat.st_size // (1024 ** 3)} GiB). "
                        "Maximum allowed size is 1 GiB."
                    ),
                )

            current_mtime = _stat.st_mtime_ns if _stat else 0
            current_size = _stat.st_size if _stat else 0
        else:
            current_mtime = 0
            current_size = 0

        # ---- Pre-read validation ---------------------------------------------
        # Only require that read_file has been called at least once for this
        # path. A partial read (offset/limit) is accepted: old_string is
        # matched against freshly re-read content below, and the external
        # modification check still rejects edits against a stale read.
        # Requiring a *full* read here would make large files — which
        # read_file itself forces into partial reads via MAX_LINES_TO_READ /
        # MAX_TOKENS — permanently uneditable.
        read_state = _FILE_READ_REGISTRY.get(file_path)
        if read_state is None:
            return ToolOutput(
                success=False,
                error=(
                    f"File must be read before editing. "
                    f"Call read_file on '{file_path}' first."
                ),
            )

        # ---- External modification check (timestamp + size dual check) -----------
        if not is_unc and (read_state.mtime_ns != current_mtime or read_state.size_bytes != current_size):
            content_unchanged = False
            if read_state.content is not None:
                try:
                    if is_office:
                        compare_content = await _read_office_plain_text_async(file_path)
                    else:
                        compare_content, _ = await self._read_existing_text(file_path)
                    compare_content = compare_content.replace("\r\n", "\n")
                    content_unchanged = compare_content == read_state.content
                except Exception:
                    content_unchanged = False

            if not content_unchanged:
                _FILE_READ_REGISTRY.pop(file_path, None)
                return ToolOutput(
                    success=False,
                    error=(
                        f"'{file_path}' has been modified externally since it was last read. "
                        "Re-read the file before editing."
                    ),
                )

        # ---- Read content (Office: extracted text; text: raw + EOL) --------------
        try:
            if is_office:
                content = await _read_office_plain_text_async(file_path)
                raw = b""
                eol = "\n"
            else:
                content, raw = await self._read_existing_text(file_path)
                eol = self._detect_eol(raw)
        except Exception as exc:
            return ToolOutput(success=False, error=str(exc))

        # Normalise to LF internally for matching and replacement.
        content_lf = content.replace("\r\n", "\n")

        # ---- XML desanitization + trailing whitespace stripping ------------------
        old_str_clean = self._desanitize(old_str).replace("\r\n", "\n")
        _, ext = os.path.splitext(file_path.lower())
        preserve_md = ext in self._MD_EXTENSIONS
        new_str_clean = self._desanitize(new_str).replace("\r\n", "\n")
        if not preserve_md:
            new_str_clean = self._strip_trailing_whitespace(new_str_clean)

        # ---- Matching + quote tolerance ------------------------------------------
        match_str = old_str_clean
        if match_str not in content_lf:
            variant = self._try_quote_variants(content_lf, old_str_clean)
            if variant is None:
                return ToolOutput(
                    success=False,
                    error=self._old_string_not_found_error(
                        file_path, old_str_clean, new_str_clean, content_lf
                    ),
                )
            match_str = variant
            new_str_clean = self._preserve_quote_style(old_str_clean, match_str, new_str_clean)

        # ---- Uniqueness validation -----------------------------------------------
        count = content_lf.count(match_str)
        if not replace_all and count > 1:
            return ToolOutput(
                success=False,
                error=(
                    f"old_string matches {count} times in '{file_path}'. "
                    "Provide more surrounding context to make it unique, "
                    "or set replace_all=true to replace every occurrence."
                ),
            )

        # ---- Perform replacement -------------------------------------------------
        if replace_all:
            new_content_lf = content_lf.replace(match_str, new_str_clean)
            replaced = count
        else:
            new_content_lf = content_lf.replace(match_str, new_str_clean, 1)
            replaced = 1

        # Restore original EOL style for plain text; Office writers use LF.
        new_content = new_content_lf.replace("\n", eol) if eol == "\r\n" else new_content_lf

        # ---- Write back ----------------------------------------------------------
        if is_office:
            try:
                await _write_office_document_async(file_path, new_content_lf)
            except Exception as exc:
                return ToolOutput(success=False, error=f"Write failed: {exc}")
        else:
            write_res = await self.operation.fs().write_file(
                file_path,
                new_content,
                prepend_newline=False,
                options={"expected_content_sha256": hashlib.sha256(raw).hexdigest()},
            )
            if write_res.code != StatusCode.SUCCESS.code:
                return ToolOutput(success=False, error=f"Write failed: {write_res.message}")

        # Update registry so the next edit doesn't require a re-read.
        if self.operation.mode == OperationMode.SANDBOX:
            # 沙箱模式：宿主 stat 不可用，以写入内容直接注册（mtime/size 按 0），
            # 对齐 WriteFileTool 写后注册的沙箱分支；旧逻辑 stat 失败 pop 会把
            # 注册弹掉，下一次编辑又被强制重读（评审 #205655567）。
            registered = new_content_lf
            line_count = len(registered.splitlines()) if registered else 0
            _FILE_READ_REGISTRY[file_path] = _FileReadState(
                mtime_ns=0,
                size_bytes=0,
                is_partial=False,
                content=registered,
                total_lines=line_count,
                read_ranges=[(1, line_count)] if line_count > 0 else [],
            )
        else:
            try:
                _st2 = os.stat(file_path)
                registered = new_content_lf
                if is_office:
                    try:
                        registered = (await _read_office_plain_text_async(file_path)).replace("\r\n", "\n")
                    except Exception as exc:
                        logger.warning(
                            "[EditFileTool] Failed to read back Office document %s for registry: %s",
                            file_path, exc,
                        )
                line_count = len(registered.splitlines()) if registered else 0
                _FILE_READ_REGISTRY[file_path] = _FileReadState(
                    mtime_ns=_st2.st_mtime_ns,
                    size_bytes=_st2.st_size,
                    is_partial=False,
                    content=registered,
                    total_lines=line_count,
                    read_ranges=[(1, line_count)] if line_count > 0 else [],
                )
            except OSError:
                _FILE_READ_REGISTRY.pop(file_path, None)

        _session = get_current_session()
        if _session is not None:
            _history_path = self._build_history_path(_session)
            await _append_op_history(_history_path, file_path, "edit", content, new_content)

        return ToolOutput(
            success=True,
            data={"file_path": file_path, "replacements": replaced},
        )

    async def stream(self, inputs: Dict[str, Any], **kwargs) -> AsyncIterator[Any]:
        if False:
            yield None


class GlobTool(Tool):
    DEFAULT_MAX_RESULTS: int = 100

    def __init__(self, operation: SysOperation, language: str = "cn", agent_id: Optional[str] = None):
        super().__init__(
            build_tool_card(
                "glob",
                "GlobTool",
                language,
                agent_id=agent_id,
                options=ToolCardBuildOptions(parallel_safe=True),
            )
        )
        self.operation = operation

    def _resolve_search_path(self, path: Optional[str]) -> str:
        if path:
            return _resolve_tool_file_path(self.operation, path)
        work_dir = get_cwd()
        if _is_remote_posix_cwd(work_dir):
            # 远端工作区：cwd 已是沙箱侧 POSIX 路径，Windows 的
            # ``Path.resolve()`` 会补盘符（/workspace → C:\workspace），
            # 作为默认搜索根转发给载体后必然失配。原样返回沙箱路径。
            return work_dir
        return str(pathlib.Path(work_dir).expanduser().resolve())

    def _relativize_paths(self, paths: List[str], base_path: str) -> List[str]:
        # FsOperation.search_files resolves symlinks internally (via Path.resolve),
        # so returned file paths may live under e.g. /private/var on macOS while
        # the caller-supplied base_path is /var. Normalize the base to real path
        # so os.path.relpath does not produce "../../../" against a symlinked root.
        resolved_base = str(pathlib.Path(base_path).resolve())
        relative_paths: List[str] = []
        for item in paths:
            try:
                relative_paths.append(os.path.relpath(item, resolved_base))
            except ValueError:
                relative_paths.append(item)
        return relative_paths

    @staticmethod
    def _expand_brace_pattern(pattern: str) -> List[str]:
        """Expand shell-style brace patterns like *.{py,js} into ['*.py', '*.js']."""
        if '{' not in pattern or '}' not in pattern:
            return [pattern]

        def expand_group(s: str) -> List[str]:
            match = re.search(r'\{([^{}]*)\}', s)
            if not match:
                return [s]
            prefix = s[:match.start()]
            suffix = s[match.end():]
            results = []
            for opt in match.group(1).split(','):
                results.extend(expand_group(prefix + opt.strip() + suffix))
            return results

        return expand_group(pattern)

    async def invoke(self, inputs: Dict[str, Any], **kwargs) -> ToolOutput:
        pattern = inputs.get("pattern")
        if not pattern:
            return ToolOutput(success=False, error="pattern is required")

        try:
            path = self._resolve_search_path(inputs.get("path"))
        except ValueError as exc:
            return ToolOutput(success=False, error=str(exc))

        started_at = time.perf_counter()

        expanded_patterns = self._expand_brace_pattern(pattern)
        all_matching_files: List[str] = []
        seen: set = set()

        for pat in expanded_patterns:
            res = await self.operation.fs().search_files(path, pat)
            if res.code != StatusCode.SUCCESS.code:
                return ToolOutput(success=False, error=res.message)
            if res.data:
                for item in res.data.matching_files:
                    if item.path not in seen:
                        seen.add(item.path)
                        all_matching_files.append(item.path)

        truncated = len(all_matching_files) > self.DEFAULT_MAX_RESULTS
        limited_files = all_matching_files[:self.DEFAULT_MAX_RESULTS]
        filenames = self._relativize_paths(limited_files, path)
        duration_ms = int((time.perf_counter() - started_at) * 1000)

        return ToolOutput(
            success=True,
            data={
                "durationMs": duration_ms,
                "numFiles": len(filenames),
                "filenames": filenames,
                "truncated": truncated,
                "matching_files": limited_files,
                "count": len(filenames),
            }
        )

    async def stream(self, inputs: Dict[str, Any], **kwargs) -> AsyncIterator[Any]:
        pass


class ListDirTool(Tool):

    def __init__(self, operation: SysOperation, language: str = "cn", agent_id: Optional[str] = None):
        super().__init__(
            build_tool_card(
                "list_files",
                "ListDirTool",
                language,
                agent_id=agent_id,
                options=ToolCardBuildOptions(parallel_safe=True),
            )
        )
        self.operation = operation

    async def invoke(self, inputs: Dict[str, Any], **kwargs) -> ToolOutput:
        show_hidden = inputs.get("show_hidden", False)
        # 相对路径（含缺省 "."）统一经 _resolve_tool_file_path 解析（评审
        # CR-003：同族工具均已接入）：远端模式下落点跟随 agent 侧 get_cwd()
        # 推进（cd sub 后 list_files() → /workspace/sub），而不是载体 sidecar
        # 进程自身的 cwd；本地模式与 local fs op 的 get_cwd() 基准语义等价。
        try:
            path = _resolve_tool_file_path(self.operation, inputs.get("path", "."))
        except ValueError as exc:
            return ToolOutput(success=False, error=str(exc))

        files_res = await self.operation.fs().list_files(path)
        dirs_res = await self.operation.fs().list_directories(path)

        if files_res.code != StatusCode.SUCCESS.code:
            return ToolOutput(success=False, error=f"列出文件失败: {files_res.message}")
        if dirs_res.code != StatusCode.SUCCESS.code:
            return ToolOutput(success=False, error=f"列出目录失败: {dirs_res.message}")

        files = [item.name for item in files_res.data.list_items] if files_res.data else []
        dirs = [item.name for item in dirs_res.data.list_items] if dirs_res.data else []

        if not show_hidden:
            files = [f for f in files if not f.startswith('.')]
            dirs = [d for d in dirs if not d.startswith('.')]

        files.sort()
        dirs.sort()

        return ToolOutput(
            success=True,
            data={
                "files": files,
                "dirs": dirs
            }
        )

    async def stream(self, inputs: Dict[str, Any], **kwargs) -> AsyncIterator[Any]:
        pass


class GrepTool(Tool):
    DEFAULT_HEAD_LIMIT: int = 250
    MAX_COLUMNS: int = 500
    VCS_DIRECTORIES_TO_EXCLUDE: Tuple[str, ...] = (".git", ".svn", ".hg", ".bzr", ".jj", ".sl")

    def __init__(self, operation: SysOperation, language: str = "cn", agent_id: Optional[str] = None):
        super().__init__(
            build_tool_card(
                "grep",
                "GrepTool",
                language,
                agent_id=agent_id,
                options=ToolCardBuildOptions(parallel_safe=True),
            )
        )
        self.operation = operation

    @staticmethod
    def _shell_quote(value: Any) -> str:
        text = str(value)
        if os.name == "nt":
            return "'" + text.replace("'", "''") + "'"
        return shlex.quote(text)

    @staticmethod
    def _as_bool(value: Any, default: bool = False) -> bool:
        if value is None:
            return default
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        text = str(value).strip().lower()
        if text in {"1", "true", "yes", "on"}:
            return True
        if text in {"0", "false", "no", "off"}:
            return False
        return default

    @staticmethod
    def _as_int(value: Any, default: Optional[int] = None) -> Optional[int]:
        if value is None or value == "":
            return default
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    @classmethod
    def _apply_head_limit(
            cls, items: List[str], limit: Optional[int], offset: int = 0
    ) -> Tuple[List[str], Optional[int]]:
        offset = max(0, offset)
        if limit == 0:
            return items[offset:], None

        effective_limit = limit if limit is not None else cls.DEFAULT_HEAD_LIMIT
        sliced = items[offset: offset + effective_limit]
        was_truncated = len(items) - offset > effective_limit
        return sliced, effective_limit if was_truncated else None

    @staticmethod
    def _split_glob_patterns(glob_value: Optional[str]) -> List[str]:
        if not glob_value:
            return []

        glob_patterns: List[str] = []
        for raw_pattern in str(glob_value).split():
            if "{" in raw_pattern and "}" in raw_pattern:
                glob_patterns.append(raw_pattern)
            else:
                glob_patterns.extend(part for part in raw_pattern.split(",") if part)
        return glob_patterns

    def _resolve_search_path(self, path: Optional[str]) -> str:
        if path:
            return _resolve_tool_file_path(self.operation, path)
        work_dir = get_cwd()
        if _is_remote_posix_cwd(work_dir):
            # 远端工作区：cwd 已是沙箱侧 POSIX 路径，Windows 的
            # ``Path.resolve()`` 会补盘符（/workspace → C:\workspace），
            # 作为默认搜索根转发给载体后必然失配。原样返回沙箱路径。
            return work_dir
        return str(pathlib.Path(work_dir).expanduser().resolve())

    def _build_rg_command(
            self,
            *,
            pattern: str,
            path: str,
            glob: Optional[str],
            output_mode: str,
            context_before: Optional[int],
            context_after: Optional[int],
            context_c: Optional[int],
            context: Optional[int],
            show_line_numbers: bool,
            case_insensitive: bool,
            file_type: Optional[str],
            multiline: bool,
    ) -> str:
        parts: List[str] = [
            "rg",
            "--hidden",
            "--color=never",
            "--max-columns",
            str(self.MAX_COLUMNS),
        ]

        if multiline:
            parts.extend(["-U", "--multiline-dotall"])
        if case_insensitive:
            parts.append("-i")

        if output_mode == "files_with_matches":
            parts.append("-l")
        elif output_mode == "count":
            parts.append("-c")
        elif show_line_numbers:
            parts.append("-n")

        if output_mode == "content":
            if context is not None:
                parts.extend(["-C", str(context)])
            elif context_c is not None:
                parts.extend(["-C", str(context_c)])
            else:
                if context_before is not None:
                    parts.extend(["-B", str(context_before)])
                if context_after is not None:
                    parts.extend(["-A", str(context_after)])

        for directory in self.VCS_DIRECTORIES_TO_EXCLUDE:
            parts.extend(["--glob", self._shell_quote(f"!{directory}")])

        if file_type:
            parts.extend(["--type", self._shell_quote(file_type)])

        for glob_pattern in self._split_glob_patterns(glob):
            parts.extend(["--glob", self._shell_quote(glob_pattern)])

        if pattern.startswith("-"):
            parts.extend(["-e", self._shell_quote(pattern)])
        else:
            parts.append(self._shell_quote(pattern))

        parts.append(self._shell_quote(path))
        return " ".join(parts)

    def _build_select_string_command(
            self,
            *,
            pattern: str,
            path: str,
            glob: Optional[str],
            output_mode: str,
            context_before: Optional[int],
            context_after: Optional[int],
            context_c: Optional[int],
            context: Optional[int],
            case_insensitive: bool,
    ) -> str:
        """Build a PowerShell Select-String command as fallback when rg is unavailable on Windows."""
        sq = self._shell_quote

        # Expand {ts,tsx} brace syntax — PS -like doesn't support it
        glob_patterns = self._split_glob_patterns(glob)
        expanded_globs: List[str] = []
        for p in glob_patterns:
            m = re.match(r'^(.*)\{([^}]+)\}(.*)$', p)
            if m:
                expanded_globs.extend(f"{m.group(1)}{alt}{m.group(3)}" for alt in m.group(2).split(","))
            else:
                expanded_globs.append(p)

        # Context lines: -C / context takes priority over -B / -A
        effective_c = context if context is not None else context_c
        ctx_b = effective_c if effective_c is not None else (context_before or 0)
        ctx_a = effective_c if effective_c is not None else (context_after or 0)

        # VCS exclusion regex for -notmatch: (\\|/)(\.git|\.svn|...)(\\|/|$)
        vcs_alts = "|".join(d.replace(".", r"\.") for d in self.VCS_DIRECTORIES_TO_EXCLUDE)
        vcs_pat = sq(r"(\\|/)(" + vcs_alts + r")(\\|/|$)")

        # --- Pipeline stages ---
        pipeline: List[str] = []

        # Stage 1: file enumeration + VCS pruning
        is_file = os.path.isfile(path)
        if is_file:
            pipeline.append(f"Get-Item -LiteralPath {sq(path)}")
        else:
            pipeline.append(f"Get-ChildItem -LiteralPath {sq(path)} -Recurse -File")
            pipeline.append(f"Where-Object {{ $_.FullName -notmatch {vcs_pat} }}")

        # Stage 2: glob filter (skip for single-file input)
        if expanded_globs and not is_file:
            conds = " -or ".join(f"$_.Name -like {sq(p)}" for p in expanded_globs)
            pipeline.append(f"Where-Object {{ {conds} }}")

        # Stage 3: Select-String
        # Default is case-insensitive; -CaseSensitive enables exact matching
        cs_flag = " -CaseSensitive" if not case_insensitive else ""
        ctx_flag = f" -Context {ctx_b},{ctx_a}" if output_mode == "content" and (ctx_b or ctx_a) else ""
        pipeline.append(f"Select-String -Pattern {sq(pattern)}{cs_flag}{ctx_flag}")

        # Stage 4: output formatting to match rg/grep line format
        if output_mode == "files_with_matches":
            pipeline.append("Select-Object -ExpandProperty Path -Unique")
        elif output_mode == "count":
            pipeline.append("Group-Object Path | ForEach-Object { \"$($_.Name):$($_.Count)\" }")
        elif ctx_b or ctx_a:
            # Manually expand PreContext / PostContext arrays into filepath:linenum:content lines
            pipeline.append(
                "ForEach-Object {"
                " $m=$_; $p=$m.Context.PreContext.Length;"
                " for($i=0;$i-lt$p;$i++){ \"$($m.Path):$([int]$m.LineNumber-$p+$i):$($m.Context.PreContext[$i])\" };"
                " \"$($m.Path):$($m.LineNumber):$($m.Line)\";"
                " for($i=0;$i-lt$m.Context.PostContext.Length;$i++)"
                "{ \"$($m.Path):$([int]$m.LineNumber+1+$i):$($m.Context.PostContext[$i])\" }"
                " }"
            )
        else:
            pipeline.append("ForEach-Object { \"$($_.Path):$($_.LineNumber):$($_.Line)\" }")

        return "$ErrorActionPreference='SilentlyContinue'; " + " | ".join(pipeline)

    def _build_grep_command(
            self,
            *,
            pattern: str,
            path: str,
            glob: Optional[str],
            output_mode: str,
            context_before: Optional[int],
            context_after: Optional[int],
            context_c: Optional[int],
            context: Optional[int],
            show_line_numbers: bool,
            case_insensitive: bool,
            multiline: bool,
    ) -> Optional[str]:
        if multiline:
            return None

        parts: List[str] = ["grep", "-R", "--binary-files=without-match"]

        for directory in self.VCS_DIRECTORIES_TO_EXCLUDE:
            parts.append(f"--exclude-dir={self._shell_quote(directory)}")

        if case_insensitive:
            parts.append("-i")

        if output_mode == "files_with_matches":
            parts.append("-l")
        elif output_mode == "count":
            parts.append("-c")
        elif show_line_numbers:
            parts.append("-n")

        if output_mode == "content":
            if context is not None:
                parts.extend(["-C", str(context)])
            elif context_c is not None:
                parts.extend(["-C", str(context_c)])
            else:
                if context_before is not None:
                    parts.extend(["-B", str(context_before)])
                if context_after is not None:
                    parts.extend(["-A", str(context_after)])

        for glob_pattern in self._split_glob_patterns(glob):
            parts.append(f"--include={self._shell_quote(glob_pattern)}")

        parts.extend([self._shell_quote(pattern), self._shell_quote(path)])
        return " ".join(parts)

    @staticmethod
    def _extract_file_path_from_line(line: str, mode: str) -> Optional[str]:
        if not line:
            return None
        if mode == "files_with_matches":
            return line
        if mode == "count":
            if ":" not in line:
                return None
            return line.rsplit(":", 1)[0]

        match = re.match(r"^(.*?):(\d+|[-]+):(.*)$", line)
        if match:
            return match.group(1)
        return line.split(":", 1)[0] if ":" in line else None

    @staticmethod
    def _relativize_line(line: str, base_path: str, mode: str) -> str:
        file_path = GrepTool._extract_file_path_from_line(line, mode)
        if not file_path:
            return line

        try:
            relative_path = os.path.relpath(file_path, base_path)
        except ValueError:
            return line

        if mode == "files_with_matches":
            return relative_path

        prefix = file_path + ":"
        if line.startswith(prefix):
            return relative_path + ":" + line[len(prefix):]
        return line

    def _build_structured_output(
            self,
            *,
            stdout: str,
            stderr: str,
            exit_code: int,
            output_mode: str,
            head_limit: Optional[int],
            offset: int,
            base_path: str,
    ) -> Dict[str, Any]:
        raw_lines = [line for line in stdout.splitlines() if line.strip()]
        limited_lines, applied_limit = self._apply_head_limit(raw_lines, head_limit, offset)
        final_lines = [self._relativize_line(line, base_path, output_mode) for line in limited_lines]
        content = "\n".join(final_lines)

        data: Dict[str, Any] = {
            "stdout": content,
            "stderr": stderr,
            "exit_code": exit_code,
            "mode": output_mode,
            "appliedOffset": offset if offset > 0 else None,
            "appliedLimit": applied_limit,
        }

        if output_mode == "content":
            data.update({
                "content": content,
                "filenames": [],
                "numFiles": 0,
                "numLines": len(final_lines),
                "count": len(final_lines),
            })
            return data

        if output_mode == "count":
            total_matches = 0
            file_count = 0
            for line in final_lines:
                if ":" not in line:
                    continue
                count_str = line.rsplit(":", 1)[1]
                try:
                    total_matches += int(count_str)
                    file_count += 1
                except ValueError:
                    continue
            data.update({
                "content": content,
                "filenames": [],
                "numFiles": file_count,
                "numMatches": total_matches,
                "count": total_matches,
            })
            return data

        data.update({
            "filenames": final_lines,
            "numFiles": len(final_lines),
            "count": len(final_lines),
        })
        return data

    async def invoke(self, inputs: Dict[str, Any], **kwargs) -> ToolOutput:
        pattern = inputs.get("pattern")
        if not pattern:
            return ToolOutput(success=False, error="pattern is required")

        try:
            path = self._resolve_search_path(inputs.get("path"))
        except ValueError as exc:
            return ToolOutput(success=False, error=str(exc))

        output_mode = str(inputs.get("output_mode") or "content")
        if output_mode not in {"content", "files_with_matches", "count"}:
            return ToolOutput(success=False, error="output_mode must be one of: content, files_with_matches, count")

        ignore_case = self._as_bool(inputs.get("-i", inputs.get("ignore_case", False)))
        show_line_numbers = self._as_bool(inputs.get("-n", True), default=True)
        context_before = self._as_int(inputs.get("-B"))
        context_after = self._as_int(inputs.get("-A"))
        context_c = self._as_int(inputs.get("-C"))
        context = self._as_int(inputs.get("context"))
        head_limit = self._as_int(inputs.get("head_limit"))
        offset = self._as_int(inputs.get("offset"), 0) or 0
        multiline = self._as_bool(inputs.get("multiline", False))
        glob = inputs.get("glob")
        file_type = inputs.get("type")

        has_context_controls = any(
            value is not None for value in [context_before, context_after, context_c, context]
        )
        if output_mode != "content" and has_context_controls:
            context_before = None
            context_after = None
            context_c = None
            context = None

        if shutil.which("rg"):
            cmd = self._build_rg_command(
                pattern=str(pattern),
                path=path,
                glob=glob,
                output_mode=output_mode,
                context_before=context_before,
                context_after=context_after,
                context_c=context_c,
                context=context,
                show_line_numbers=show_line_numbers,
                case_insensitive=ignore_case,
                file_type=file_type,
                multiline=multiline,
            )
        elif os.name == "nt":
            if file_type:
                return ToolOutput(success=False, error="type filter requires ripgrep (rg) to be installed")
            if multiline:
                return ToolOutput(success=False, error="multiline search requires ripgrep (rg) to be installed")
            cmd = self._build_select_string_command(
                pattern=str(pattern),
                path=path,
                glob=glob,
                output_mode=output_mode,
                context_before=context_before,
                context_after=context_after,
                context_c=context_c,
                context=context,
                case_insensitive=ignore_case,
            )
        else:
            if file_type:
                return ToolOutput(success=False, error="type filter requires ripgrep (rg) to be installed")
            cmd = self._build_grep_command(
                pattern=str(pattern),
                path=path,
                glob=glob,
                output_mode=output_mode,
                context_before=context_before,
                context_after=context_after,
                context_c=context_c,
                context=context,
                show_line_numbers=show_line_numbers,
                case_insensitive=ignore_case,
                multiline=multiline,
            )
            if cmd is None:
                return ToolOutput(success=False, error="multiline search requires ripgrep (rg) to be installed")

        shell_type = "powershell" if os.name == "nt" else "auto"
        res = await self.operation.shell().execute_cmd(cmd, timeout=30, shell_type=shell_type)

        if res.code != StatusCode.SUCCESS.code:
            return ToolOutput(success=False, error=res.message)

        stdout = res.data.stdout if res.data else ""
        stderr = res.data.stderr if res.data else ""
        exit_code = res.data.exit_code if res.data else -1
        success = (exit_code in [0, 1])

        return ToolOutput(
            success=success,
            data=self._build_structured_output(
                stdout=stdout,
                stderr=stderr,
                exit_code=exit_code,
                output_mode=output_mode,
                head_limit=head_limit,
                offset=offset,
                base_path=path if os.path.isdir(path) else os.path.dirname(path) or ".",
            ),
            error=stderr if not success else None
        )

    async def stream(self, inputs: Dict[str, Any], **kwargs) -> AsyncIterator[Any]:
        pass
