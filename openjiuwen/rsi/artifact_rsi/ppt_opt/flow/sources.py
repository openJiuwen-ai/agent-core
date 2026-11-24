# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Turn uploaded material folders and template files into paths agents can read."""

from __future__ import annotations

from pathlib import Path

_MATERIAL_SUFFIXES = {
    ".pdf",
    ".doc",
    ".docx",
    ".txt",
    ".md",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".bmp",
    ".tif",
    ".tiff",
}
_TEMPLATE_SUFFIXES = {".ppt", ".pptx", ".html", ".htm"}


def source_files(paths: list[str] | None, *, kind: str) -> list[str]:
    """Expand file paths and folders. A folder only keeps files of that kind."""
    suffixes = _TEMPLATE_SUFFIXES if kind == "template" else _MATERIAL_SUFFIXES
    found: list[str] = []
    seen: set[str] = set()
    for raw in paths or []:
        text = str(raw or "").strip()
        if not text:
            continue
        path = Path(text).expanduser()
        if path.is_dir():
            candidates = [
                item.resolve()
                for item in sorted(path.rglob("*"))
                if item.is_file() and not item.name.startswith(".") and item.suffix.lower() in suffixes
            ]
        else:
            candidates = [path]
        for item in candidates:
            key = str(item)
            if key in seen:
                continue
            seen.add(key)
            found.append(key)
    return found


__all__ = ["source_files"]
