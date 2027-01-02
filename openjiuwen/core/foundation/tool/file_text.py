# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""The text of a file other than a PDF, for models that can't take the file itself.

Text and code files are read as UTF-8, or as UTF-16 when they start with a byte order mark, and Word
(.docx) and Excel (.xlsx) files as the ``read_file`` tool reads them. Other types have no text here.
"""

from __future__ import annotations

import codecs
import io
from typing import IO, Optional, Union

from openjiuwen.core.common.logging import tool_logger as logger
from openjiuwen.core.foundation.tool.pdf_text import PDF_TEXT_MAX_TOKENS, estimate_text_tokens

DOCX_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
# The application/* types that hold text: data, markup and code.
_TEXT_APPLICATION_TYPES = frozenset({
    "json", "x-ndjson", "json5", "x-json5", "xml", "yaml", "x-yaml", "toml", "x-toml", "csv",
    "javascript", "typescript", "sql", "x-sql", "x-sh", "x-bash", "graphql", "x-graphql",
})


def is_text_type(mime_type: str) -> bool:
    """Whether content of ``mime_type`` is text: ``text/*``, or data, markup or code such as JSON, YAML or XML."""
    kind, _, subtype = mime_type.lower().partition("/")
    if kind == "text":
        return True
    return kind == "application" and (subtype in _TEXT_APPLICATION_TYPES or subtype.endswith(("+json", "+xml")))


def extract_file_text(content: bytes, mime_type: str, *, max_tokens: int = PDF_TEXT_MAX_TOKENS) -> Optional[str]:
    """The text of a file of ``mime_type`` (lowercase) that isn't a PDF, cut to ``max_tokens``.

    Empty for a type with no reader here, and for a Word or Excel file whose library isn't installed.
    None for a file that can't be read: text that is neither UTF-8 nor UTF-16 with a byte order mark, or
    a damaged Word or Excel file. Providers refuse some of these, so the caller sends a note in its place
    everywhere; it is logged once as a warning, without its content.
    """
    try:
        if is_text_type(mime_type):
            bom = content.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE))
            # Without its final line break, which would leave a blank line before what follows it.
            text = content.decode("utf-16" if bom else "utf-8-sig").rstrip("\r\n")
        elif mime_type == DOCX_TYPE:
            text = docx_text(io.BytesIO(content))
        elif mime_type == XLSX_TYPE:
            text = xlsx_text(io.BytesIO(content))
        else:
            return ""
    except ImportError as exc:
        logger.warning(
            "A file of %d bytes (%s) has no text here: %s isn't installed", len(content), mime_type, exc.name
        )
        return ""
    except Exception as exc:  # python-docx and openpyxl raise many types for a damaged file
        # Only the error's type is logged: its message can quote the file.
        logger.warning(
            "A file of %d bytes (%s) can't be read (%s); a note goes in its place",
            len(content), mime_type, type(exc).__name__,
        )
        return None
    if estimate_text_tokens(text) <= max_tokens:
        return text
    return f"{text[:max_tokens * 4].rstrip()}\n… (truncated — {max_tokens}-token budget reached)"


def docx_text(source: Union[str, IO[bytes]]) -> str:
    """Extract paragraphs and tables from a .docx file (a path or an open file) as Markdown-like text."""
    from docx import Document

    document = Document(source)
    parts: list[str] = []

    for paragraph in document.paragraphs:
        text = paragraph.text.strip()
        if not text:
            continue
        style_name = paragraph.style.name if paragraph.style else ""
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

    for table in document.tables:
        if not table.rows:
            continue
        table_lines: list[str] = []
        header_cells = [cell.text.replace("|", "\\|").strip() for cell in table.rows[0].cells]
        table_lines.append("| " + " | ".join(header_cells) + " |")
        table_lines.append("| " + " | ".join("---" for _ in header_cells) + " |")
        for row in table.rows[1:]:
            cells = [cell.text.replace("|", "\\|").strip() for cell in row.cells]
            table_lines.append("| " + " | ".join(cells) + " |")
        parts.append("\n".join(table_lines))

    return "\n\n".join(parts)


def xlsx_text(source: Union[str, IO[bytes]]) -> str:
    """Extract worksheet names, cells and rows from an .xlsx file (a path or an open file) as text."""
    from openpyxl import load_workbook

    parts: list[str] = []
    workbook = load_workbook(source, read_only=True, data_only=True)
    try:
        for worksheet in workbook.worksheets:
            table_lines: list[str] = [f"## {worksheet.title}"]
            first_row = True
            for row in worksheet.iter_rows(values_only=True):
                cells = [str(cell) if cell is not None else "" for cell in row]
                if not any(cells):
                    continue
                escaped = [cell.replace("|", "\\|") for cell in cells]
                table_lines.append("| " + " | ".join(escaped) + " |")
                if first_row:
                    table_lines.append("| " + " | ".join("---" for _ in cells) + " |")
                    first_row = False
            parts.append("\n".join(table_lines))
    finally:
        workbook.close()

    return "\n\n".join(parts)
