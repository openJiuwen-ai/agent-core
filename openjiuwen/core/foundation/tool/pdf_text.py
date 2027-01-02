# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""The text of a PDF, page by page within a token budget, for models that can't take the file itself."""

from __future__ import annotations

import io
from typing import Any, Callable, Optional

import pdfplumber

from openjiuwen.core.common.logging import tool_logger as logger

# The text budget of a PDF shown as text instead of the file (ReadFileTool's limit per read).
PDF_TEXT_MAX_TOKENS = 25_000


def estimate_text_tokens(text: str) -> int:
    """Rough token estimate: about 4 characters per token."""
    return max(1, len(text) // 4)


def pdf_pages_text(
    pdf: Any,
    start: int,
    end: int,
    *,
    max_tokens: int,
    estimate_tokens: Callable[[str], int] = estimate_text_tokens,
) -> str:
    """The text of pages ``start`` to ``end`` (1-based, inclusive) of an open pdfplumber PDF.

    Each page is a ``## Page N`` block. Pages stop once the next one would go over ``max_tokens``
    (the first page is always kept), with a line saying how many pages were extracted.
    """
    page_count = end - start + 1
    spent = 0
    parts = []
    extracted_count = 0
    for page_no in range(start, end + 1):
        page_text = pdf.pages[page_no - 1].extract_text() or ""
        page_block = f"## Page {page_no}\n{page_text}".rstrip()
        page_tokens = estimate_tokens(page_block)
        if extracted_count > 0 and spent + page_tokens > max_tokens:
            parts.append(
                f"… (truncated — {extracted_count}/{page_count} pages extracted, "
                f"{max_tokens}-token budget reached)"
            )
            break
        spent += page_tokens
        parts.append(page_block)
        extracted_count += 1
    return "\n\n".join(parts).strip()


def extract_pdf_text(content: bytes, *, max_tokens: int = PDF_TEXT_MAX_TOKENS) -> Optional[str]:
    """The text of a whole PDF (see :func:`pdf_pages_text`).

    "" when the PDF has no text, as a scanned one; None when it can't be read: reading it raises, as for a
    damaged or cut-off file, or it has no pages. Either failure is logged once as a warning, without the
    file's content. ``MemoryError`` is raised again after it is logged, since it says nothing about the
    PDF: the caller decides what the model gets, and doesn't keep that result.
    """
    try:
        with pdfplumber.open(io.BytesIO(content)) as pdf:
            text = pdf_pages_text(pdf, 1, len(pdf.pages), max_tokens=max_tokens) if pdf.pages else None
    except Exception as exc:  # pdfplumber and pdfminer raise many types for a damaged PDF
        # Only the error's type is logged: its message can quote the file.
        logger.warning(
            "A PDF of %d bytes can't be read (%s); a note goes in its place", len(content), type(exc).__name__
        )
        if isinstance(exc, MemoryError):
            raise
        return None
    if text is None:
        logger.warning("A PDF of %d bytes has no pages; a note goes in its place", len(content))
        return None
    # A scanned PDF has page headings and nothing else.
    has_text = any(line and not line.startswith("## Page ") for line in text.splitlines())
    return text if has_text else ""
