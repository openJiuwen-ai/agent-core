# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""A small Word file and a small Excel file, each with a heading and a two-row table."""

from __future__ import annotations

import io

from docx import Document
from openpyxl import Workbook


def tiny_docx(code: str) -> bytes:
    """A Word file with the heading "Codes", the line "The code is ``code``" and a table of name and code."""
    document = Document()
    document.add_heading("Codes", level=1)
    document.add_paragraph(f"The code is {code}")
    table = document.add_table(rows=2, cols=2)
    for (row, col), text in {(0, 0): "name", (0, 1): "code", (1, 0): "main", (1, 1): code}.items():
        table.cell(row, col).text = text
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


def tiny_xlsx(code: str) -> bytes:
    """An Excel file with one sheet, "Codes", holding the rows (name, code) and (main, ``code``)."""
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Codes"
    sheet.append(["name", "code"])
    sheet.append(["main", code])
    out = io.BytesIO()
    workbook.save(out)
    return out.getvalue()
