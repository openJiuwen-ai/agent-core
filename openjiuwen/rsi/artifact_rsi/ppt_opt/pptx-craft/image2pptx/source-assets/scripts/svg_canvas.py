#!/usr/bin/env python3
"""Batch-canvas policy for the image2pptx route.

仓内新增模块（见 ../SKILL.md）。从 `preflight_svg.py` 拆出：合并模式只有一个幻灯片
尺寸（`sldSz`），各页画布不同时组页必然留下整条白边（画布小的页按 1:1 落笔），
所以「逐页画布 == 批次画布」必须是确定性检查而不是口头约定。
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path

from svg_common import NUMBER, length

# 画布比对的舍入容差（px）：作者按等比系数换算坐标时的亚像素误差应当放行。
CANVAS_TOLERANCE = 1.0


def canvas_size(root: ET.Element) -> tuple[float, float]:
    """Return the canvas extent from viewBox, falling back to width/height."""
    view_box = root.get("viewBox", "")
    parts = re.findall(NUMBER, view_box)
    if len(parts) == 4:
        width, height = float(parts[2]), float(parts[3])
        if width > 0 and height > 0:
            return width, height
    return length(root.get("width"), 1.0) or 0.0, length(root.get("height"), 1.0) or 0.0


def parse_canvas(value: str) -> tuple[float, float] | None:
    """Parse ``WxH`` / ``W×H`` / ``W,H`` into a positive canvas size."""
    parts = NUMBER.findall(value or "")
    if len(parts) != 2:
        return None
    width, height = float(parts[0]), float(parts[1])
    return (width, height) if width > 0 and height > 0 else None


def canvas_findings(module, svg_paths: list[Path], expected: tuple[float, float] | None) -> list:
    """Batch-canvas gate: every page of one deck must share one canvas."""

    def make(level: str, code: str, message: str, element: str | None = None):
        return module.Finding(level, code, message, element)

    findings: list = []
    measured: list[tuple[Path, float, float]] = []
    for path in svg_paths:
        try:
            root = ET.parse(path).getroot()
        except (ET.ParseError, OSError) as exc:
            findings.append(make("ERROR", "invalid-xml", str(exc), path.name))
            continue
        width, height = canvas_size(root)
        if width <= 0 or height <= 0:
            findings.append(make(
                "ERROR",
                "degenerate-canvas",
                f"画布尺寸必须为正数，实际 {width:g}x{height:g}",
                path.name,
            ))
            continue
        measured.append((path, width, height))

    if expected is not None:
        for path, width, height in measured:
            if (
                abs(width - expected[0]) > CANVAS_TOLERANCE
                or abs(height - expected[1]) > CANVAS_TOLERANCE
            ):
                findings.append(make(
                    "ERROR",
                    "canvas-mismatch",
                    f"画布 {width:g}x{height:g} != 批次画布 {expected[0]:g}x{expected[1]:g}；"
                    "合并模式各页必须共用同一批次画布，按 s = min(W/w, H/h) 等比贴合后重画"
                    "（见 image-to-pptx 路由 §批次画布）",
                    path.name,
                ))

    if len(measured) > 1:
        first_path, first_width, first_height = measured[0]
        if any(
            abs(width - first_width) > CANVAS_TOLERANCE or abs(height - first_height) > CANVAS_TOLERANCE
            for _path, width, height in measured
        ):
            detail = "、".join(f"{path.name} {width:g}x{height:g}" for path, width, height in measured)
            findings.append(make(
                "ERROR",
                "canvas-inconsistent",
                f"同一批次的各页画布不一致（{detail}）：组页后画布偏小的页会留下整条白边"
                "（这不是「比例不同」的合理留白），必须先按批次画布等比贴合重画再组页",
                first_path.name,
            ))
        else:
            findings.append(make(
                "INFO",
                "canvas-ok",
                f"跨页画布一致：{len(measured)} 页均为 {first_width:g}x{first_height:g}",
            ))

    return findings
