# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""A one-page PDF with a line of text, built by hand so tests need no PDF writer."""

from __future__ import annotations

import random
from itertools import accumulate


def tiny_pdf(text: str) -> bytes:
    """A valid one-page PDF showing ``text`` in Helvetica; pdfplumber extracts it back."""
    stream = f"BT /F1 12 Tf 20 100 Td ({text}) Tj ET"
    parts = (
        "%PDF-1.4\n",
        "1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        "2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        "3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 144] /Contents 4 0 R "
        "/Resources << /Font << /F1 5 0 R >> >> >>\nendobj\n",
        f"4 0 obj\n<< /Length {len(stream)} >>\nstream\n{stream}\nendstream\nendobj\n",
        "5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
    )
    # Latin-1 uses one byte per character. Each part ends where the next object or xref starts.
    *starts, xref = accumulate(map(len, parts))
    entries = "".join(f"{start:010d} 00000 n \n" for start in starts)
    size = len(starts) + 1  # Include the free entry for object zero.
    trailer = (
        f"xref\n0 {size}\n0000000000 65535 f \n{entries}"
        f"trailer\n<< /Size {size} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n"
    )
    return ("".join(parts) + trailer).encode("latin-1")


# Damage that makes pdfplumber raise while it reads the page, each with another error type:
# IndexError, pdfplumber's MalformedPDFException and TypeError.
PDF_DAMAGE = {
    "short_media_box": (b"/MediaBox [0 0 300 144]", b"/MediaBox [0 0]"),
    "text_media_box": (b"/MediaBox [0 0 300 144]", b"/MediaBox [(a) (b) (c) (d)]"),
    "text_rotate": (b"/Type /Page /Parent", b"/Type /Page /Rotate (x) /Parent"),
}


def damaged_pdf(text: str, damage: str = "text_rotate") -> bytes:
    """``tiny_pdf(text)`` with one damage from ``PDF_DAMAGE``."""
    old, new = PDF_DAMAGE[damage]
    return tiny_pdf(text).replace(old, new)


def cut_pdf(text: str, fraction: float = 0.6) -> bytes:
    """``tiny_pdf(text)`` cut to its first ``fraction``, as a cut-off download is; pdfplumber can't read it."""
    pdf = tiny_pdf(text)
    return pdf[: int(len(pdf) * fraction)]


def fuzzed_pdf(text: str, seed: int = 0) -> bytes:
    """``tiny_pdf(text)`` with 8 bytes of its catalog, page tree and page set at random.

    Those objects come before the text, so ``text`` doesn't change the damage: seed 0 makes pdfplumber
    raise, seed 1 leaves it no pages.
    """
    pdf = bytearray(tiny_pdf(text))
    end = pdf.index(b"4 0 obj")
    rng = random.Random(seed)
    for _ in range(8):
        pdf[rng.randrange(len(b"%PDF-1.4\n"), end)] = rng.randrange(256)
    return bytes(pdf)
