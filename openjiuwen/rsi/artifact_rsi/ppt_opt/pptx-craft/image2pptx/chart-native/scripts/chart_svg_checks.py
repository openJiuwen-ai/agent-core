"""SVG 锚点侧校验：锚点几何、可见性、本体越界、锚点内混入非图表内容（G1′ 的一部分）。"""
from __future__ import annotations

from pathlib import Path
from xml.etree import ElementTree as ET

import chart_spec as cs
from chart_spec import Finding


def check_anchor(anchor: cs.ChartAnchor, viewbox: tuple[float, float], label: str, findings: list[Finding]) -> None:
    if anchor.anchor_count != 1:
        findings.append(Finding(
            "ERROR", "chart-anchor-count",
            f"图表组内必须有且仅有一个 data-pptx-chart-anchor 矩形，当前 {anchor.anchor_count} 个", label,
        ))
    if anchor.rect is None:
        findings.append(Finding(
            "ERROR", "chart-anchor-geometry",
            "锚点矩形缺少可解析的 x/y/width/height（不接受 % 或 calc()）", label,
        ))
        return
    if anchor.anchor_id != anchor.chart_id:
        findings.append(Finding(
            "WARNING", "chart-anchor-id-mismatch",
            f"锚点 id={anchor.anchor_id!r} 与组 id={anchor.chart_id!r} 不一致", label,
        ))
    if not anchor.visible:
        findings.append(Finding(
            "ERROR", "chart-anchor-invisible",
            "锚点不可见（无纯色 fill 且无 stroke）：转换器会跳过该元素，注入阶段将无法定位", label,
        ))
    x, y, w, h = anchor.rect
    vb_w, vb_h = viewbox
    canvas_known = vb_w > 0 and vb_h > 0
    outside_canvas = x < -1 or y < -1 or x + w > vb_w + 1 or y + h > vb_h + 1
    if w <= 0 or h <= 0:
        findings.append(Finding("ERROR", "chart-anchor-geometry", "锚点宽高必须为正数", label))
    elif canvas_known and outside_canvas:
        findings.append(Finding(
            "ERROR", "chart-anchor-outside-canvas",
            f"锚点 {anchor.rect} 超出 viewBox {(vb_w, vb_h)}", label,
        ))

    tol = cs.BODY_TOLERANCE_PX
    unmeasurable = 0
    for item in anchor.body:
        if item.bbox is not None and not item.transformed:
            if not cs.bbox_in_rect(item.bbox, anchor.rect, tol):
                findings.append(Finding(
                    "ERROR", "chart-body-outside-anchor",
                    f"<{item.tag}> 包围盒 {tuple(round(v, 1) for v in item.bbox)} 超出锚点 {anchor.rect}"
                    "（图表本体必须落在锚点内，否则替换后会残留/丢件）", label,
                ))
        elif item.text_point is not None and not item.transformed:
            if not cs.point_in_rect(item.text_point, anchor.rect, tol + cs.TEXT_TOLERANCE_PX):
                findings.append(Finding(
                    "ERROR", "chart-body-outside-anchor",
                    f"<text> 锚点 {item.text_point} 超出锚点 {anchor.rect}", label,
                ))
        else:
            unmeasurable += 1
    if unmeasurable:
        findings.append(Finding(
            "INFO", "chart-body-unmeasurable",
            f"{unmeasurable} 个本体元素无法测量（path/transform/缺坐标），已跳过越界检查", label,
        ))


def _element_box(elem: ET.Element, tag: str) -> tuple[float, float, float, float] | None:
    """用于重叠判定的估算包围盒（元素中心足够可靠即可）。"""
    bbox = cs.measurable_bbox(tag, elem)
    if bbox is not None:
        return bbox
    if tag != "text":
        return None
    x, y = cs.user_units(elem.get("x")), cs.user_units(elem.get("y"))
    if x is None or y is None:
        return None
    size = cs.user_units(elem.get("font-size")) or 12.0
    width = max(size, len("".join(elem.itertext())) * size * 0.6)
    anchor = elem.get("text-anchor") or "start"
    x0 = x if anchor == "start" else (x - width / 2 if anchor == "middle" else x - width)
    return (x0, y - size, x0 + width, y + size * 0.2)


def check_foreign_content(svg_path: Path, anchors: dict[str, cs.ChartAnchor],
                           viewbox: tuple[float, float], findings: list[Finding]) -> None:
    """锚点矩形内出现图表组之外的元素 → 替换该区域会连带删掉它们，必须判错。"""
    root = ET.parse(svg_path).getroot()
    inside: set[int] = set()
    for elem in root.iter():
        if cs.local_name(elem.tag) == "g" and elem.get(cs.CHART_ATTR) is not None:
            inside.update(id(node) for node in elem.iter())
    canvas_area = max(1.0, viewbox[0] * viewbox[1])
    foreign: list[tuple[str, tuple[float, float, float, float]]] = []
    for elem in root.iter():
        if id(elem) in inside:
            continue
        tag = cs.local_name(elem.tag)
        if tag in ("svg", "g", "defs", "title", "desc", "marker", "style", "tspan"):
            continue
        box = _element_box(elem, tag)
        if box is None:
            continue
        if (box[2] - box[0]) * (box[3] - box[1]) >= 0.9 * canvas_area:
            continue  # 整页背景/画布底板不算外来内容
        foreign.append((tag, box))
    for chart_id, anchor in anchors.items():
        if anchor.rect is None:
            continue
        x, y, w, h = anchor.rect
        for tag, box in foreign:
            center_x, center_y = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
            if (x - 1) <= center_x <= (x + w + 1) and (y - 1) <= center_y <= (y + h + 1):
                findings.append(Finding(
                    "ERROR", "chart-anchor-overlaps-foreign-content",
                    f"锚点 {anchor.rect} 内存在图表组之外的元素 <{tag}>（中心 {center_x:.0f},{center_y:.0f}）："
                    "替换该区域会把它一起删掉，请缩小锚点或移开该元素",
                    f"anchor={chart_id}",
                ))
