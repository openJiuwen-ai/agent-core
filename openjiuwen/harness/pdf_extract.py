# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Standalone worker process for bounded PDF text extraction.

This module intentionally lives outside ``openjiuwen.harness.tools`` so that
``python -m openjiuwen.harness.pdf_extract`` does not execute the heavy tools
package ``__init__`` (which imports optional dependencies and emits framework
logs). The worker's stdout is reserved for the JSON result frame; stdout
writes from libraries or logging are redirected to stderr before any heavy
import happens.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from typing import Any

_RESULT_PREFIX = "OPENJIUWEN_PDF_RESULT "
_worker_protocol_stdout: Any = None
if __name__ == "__main__":
    _worker_protocol_stdout = sys.stdout.buffer
    sys.stdout = sys.stderr


class _TokenBudget:
    """Track cumulative token spend against a fixed extraction budget."""

    def __init__(self, max_tokens: int) -> None:
        self.max_tokens = max_tokens
        self.spent = 0

    def can_fit(self, tokens: int) -> bool:
        """Return whether another page fits within the remaining budget."""
        return self.spent + tokens <= self.max_tokens

    def spend(self, tokens: int) -> None:
        """Charge extracted page tokens to the budget."""
        self.spent += tokens


def _estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def parse_pdf_page_range(pages: str | None, total_pages: int) -> tuple[int, int] | None:
    """Parse an inclusive 1-indexed page range; None means malformed/empty."""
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


def extract_pdf_content(
    content: bytes,
    pages: str | None,
    *,
    max_tokens: int,
    max_pages: int,
    inline_threshold: int,
    native_multimodal: bool,
) -> str:
    """Extract a page range with the existing token budget and image hints."""
    import io

    import pdfplumber

    from openjiuwen.core.common.logging import logger

    with pdfplumber.open(io.BytesIO(content)) as pdf:
        total_pages = len(pdf.pages)
        if not pages and total_pages > inline_threshold:
            raise RuntimeError(
                f"This PDF has {total_pages} pages, which is too many to read at once. "
                "Use the pages parameter to specify a range (e.g., pages='1-10'). "
                f"Maximum {max_pages} pages per request."
            )

        result = parse_pdf_page_range(pages, total_pages)
        if result is None:
            raise RuntimeError(f"Invalid or empty PDF page range: '{pages}'")
        start, end = result
        page_count = end - start + 1
        if page_count > max_pages:
            raise RuntimeError(
                f"Requested {page_count} pages exceeds the maximum of "
                f"{max_pages} pages per read. Narrow the pages parameter range."
            )

        budget = _TokenBudget(max_tokens)
        parts = []
        for extracted_count, page_no in enumerate(range(start, end + 1)):
            page_text = pdf.pages[page_no - 1].extract_text() or ""
            page_block = f"## Page {page_no}\n{page_text}".rstrip()
            page_tokens = _estimate_tokens(page_block)
            if extracted_count > 0 and not budget.can_fit(page_tokens):
                parts.append(
                    f"… (truncated — {extracted_count}/{page_count} pages extracted, "
                    f"{max_tokens}-token budget reached)"
                )
                break
            budget.spend(page_tokens)
            parts.append(page_block)

        # Best-effort per-page image enumeration.  A broken outline must not
        # discard text already extracted from the other pages.
        from pdfplumber.utils.exceptions import PdfminerException

        page_image_counts: list[tuple[int, int]] = []
        for page_no in range(start, end + 1):
            try:
                count = len(pdf.pages[page_no - 1].images)
            except (PdfminerException, ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
                logger.debug("Failed to enumerate images on PDF page %s: %s", page_no, exc)
                continue
            if count > 0:
                page_image_counts.append((page_no, count))
        total_images = sum(count for _, count in page_image_counts)
        if total_images > 0:
            distribution = "、".join(f"第 {page_no} 页 {count} 张" for page_no, count in page_image_counts)
            scope = "该PDF" if start == 1 and end == len(pdf.pages) else f"本次读取范围（第 {start}-{end} 页）"
            if native_multimodal:
                parts.append(
                    f"\n\n[{scope}包含 {total_images} 张嵌入图片（{distribution}）。"
                    "如需理解图片内容，请先用 Python 提取（pdfplumber 或 PyMuPDF 均可），"
                    "然后用 read_file 读取提取出的图片文件，像素会作为图像内容直接进入你的上下文。]"
                )
            else:
                parts.append(
                    f"\n\n[{scope}包含 {total_images} 张嵌入图片（{distribution}）。"
                    "如需理解图片内容，请先用 Python 提取（pdfplumber 或 PyMuPDF 均可），"
                    "然后调用 visual_question_answering 工具识别。]"
                )
        return "\n\n".join(parts).strip()


def _worker_main(argv: list[str] | None = None) -> int:
    protocol_out = _worker_protocol_stdout
    if protocol_out is None:
        protocol_out = sys.stdout.buffer
        sys.stdout = sys.stderr
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--pages", default=None)
    parser.add_argument("--max-tokens", type=int, required=True)
    parser.add_argument("--max-pages", type=int, required=True)
    parser.add_argument("--inline-threshold", type=int, required=True)
    parser.add_argument("--native-multimodal", action="store_true")
    args = parser.parse_args(argv)
    content = sys.stdin.buffer.read()
    started = time.monotonic()
    try:
        text = extract_pdf_content(
            content,
            args.pages,
            max_tokens=args.max_tokens,
            max_pages=args.max_pages,
            inline_threshold=args.inline_threshold,
            native_multimodal=args.native_multimodal,
        )
        result = {"ok": True, "content": text, "elapsed_s": time.monotonic() - started}
    except Exception as exc:  # noqa: BLE001 - serialize library/parse errors to the parent
        result = {"ok": False, "error": str(exc), "error_type": type(exc).__name__}
    protocol_out.write(_RESULT_PREFIX.encode("ascii"))
    protocol_out.write(json.dumps(result, ensure_ascii=False).encode("utf-8"))
    protocol_out.write(b"\n")
    protocol_out.flush()
    return 0


if __name__ == "__main__":
    _worker_main()
