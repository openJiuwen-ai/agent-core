"""chart-native 共享库：SVG 锚点/本体几何解析 + chart spec 读取。

只依赖标准库。两个调用方：
  - ``validate_chart_spec.py``（G1′：spec 与 SVG 自洽校验）
  - ``inject_native_charts.py``（G3′：删锚点内形状 + 插入原生图表）
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree as ET

CHART_ATTR = "data-pptx-chart"
ANCHOR_ATTR = "data-pptx-chart-anchor"
BAR_ATTR = "data-pptx-chart-bar"
POINT_ATTR = "data-pptx-chart-point"

SUPPORTED_TYPES = ("bar", "line", "area", "pie", "doughnut")
GROUPED_TYPES = ("bar", "area")
PIE_TYPES = ("pie", "doughnut")
ORIENTATIONS = ("vertical", "horizontal")
GROUPINGS = ("clustered", "stacked")
SOURCES = ("label", "geometry")

EMU_PER_PX = 9525  # 96 dpi
# 锚点内允许的越界容差（用户单位）：描边/抗锯齿级别
BODY_TOLERANCE_PX = 1.5
# 文本锚点额外容差：text-anchor/基线导致的视觉外溢
TEXT_TOLERANCE_PX = 8.0

_NUMBER_RE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*(?:px)?\s*$")
_LIST_RE = re.compile(r"[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?")
_HEX_RE = re.compile(r"^#?(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")


@dataclass
class Finding:
    """一条预检结论（level: ERROR/WARNING/INFO）。"""

    level: str
    code: str
    message: str
    where: str = ""


def local_name(tag: object) -> str:
    """``{ns}rect`` → ``rect``。"""
    return str(tag).rsplit("}", 1)[-1]


def user_units(value: str | None) -> float | None:
    """把 SVG 长度读成用户单位数值；``%``/``calc()``/缺失一律 None。"""
    if value is None:
        return None
    match = _NUMBER_RE.match(str(value))
    return float(match.group(1)) if match else None


def parse_hex_color(value: object) -> str | None:
    """``#D95B43``/``D95B43``/``#abc`` → 6 位大写十六进制；非法返回 None。"""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not _HEX_RE.match(text):
        return None
    body = text.lstrip("#").upper()
    return body if len(body) == 6 else "".join(ch * 2 for ch in body)


@dataclass
class BodyElement:
    """图表本体内一个元素的可测几何（不可测时为 None）。"""

    tag: str
    bbox: tuple[float, float, float, float] | None = None
    text_point: tuple[float, float] | None = None
    text_size: float | None = None
    transformed: bool = False
    bar: tuple[int, int] | None = None
    point: tuple[int, int] | None = None


@dataclass
class ChartAnchor:
    """一个 ``data-pptx-chart`` 组及其锚点。"""

    chart_id: str
    anchor_id: str | None = None
    rect: tuple[float, float, float, float] | None = None
    rect_fill: str | None = None
    rect_stroke: str | None = None
    anchor_count: int = 0
    body: list[BodyElement] = field(default_factory=list)

    @property
    def visible(self) -> bool:
        fill_ok = bool(self.rect_fill) and self.rect_fill.lower() not in ("none", "transparent")
        stroke_ok = bool(self.rect_stroke) and self.rect_stroke.lower() not in ("none", "transparent")
        return fill_ok or stroke_ok


def _pair_from_index(value: str | None) -> tuple[int, int] | None:
    if value is None:
        return None
    parts = str(value).split(":")
    if len(parts) != 2:
        return None
    try:
        return int(parts[0]), int(parts[1])
    except ValueError:
        return None


def _points_bbox(value: str | None) -> tuple[float, float, float, float] | None:
    if not value:
        return None
    numbers = [float(item) for item in _LIST_RE.findall(str(value))]
    if len(numbers) < 4 or len(numbers) % 2:
        return None
    xs, ys = numbers[0::2], numbers[1::2]
    return min(xs), min(ys), max(xs), max(ys)


def measurable_bbox(tag: str, elem: ET.Element) -> tuple[float, float, float, float] | None:
    """能算出包围盒的元素（绝对/相对命令的 path 与 tspan 除外）。"""
    get = elem.get
    if tag == "rect":
        x, y = user_units(get("x")) or 0.0, user_units(get("y")) or 0.0
        w, h = user_units(get("width")), user_units(get("height"))
        return None if w is None or h is None else (x, y, x + w, y + h)
    if tag == "circle":
        cx, cy, r = user_units(get("cx")), user_units(get("cy")), user_units(get("r"))
        if None in (cx, cy, r):
            return None
        return cx - r, cy - r, cx + r, cy + r
    if tag == "ellipse":
        cx, cy = user_units(get("cx")), user_units(get("cy"))
        rx, ry = user_units(get("rx")), user_units(get("ry"))
        if None in (cx, cy, rx, ry):
            return None
        return cx - rx, cy - ry, cx + rx, cy + ry
    if tag == "line":
        x1, y1 = user_units(get("x1")), user_units(get("y1"))
        x2, y2 = user_units(get("x2")), user_units(get("y2"))
        if None in (x1, y1, x2, y2):
            return None
        return min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)
    if tag in ("polygon", "polyline"):
        return _points_bbox(get("points"))
    return None


def _walk_group(group: ET.Element) -> list[BodyElement]:
    """收集图表组内除锚点外的本体元素（含一层层嵌套的子元素）。"""
    out: list[BodyElement] = []
    for child in list(group):
        tag = local_name(child.tag)
        if tag in ("title", "desc", "defs"):
            continue
        if child.get(ANCHOR_ATTR) is not None:
            continue
        if tag == "g":
            out.extend(_walk_group(child))
            continue
        item = BodyElement(
            tag=tag,
            bbox=measurable_bbox(tag, child),
            text_point=None,
            transformed=child.get("transform") is not None,
            bar=_pair_from_index(child.get(BAR_ATTR)),
            point=_pair_from_index(child.get(POINT_ATTR)),
        )
        if tag == "text":
            x, y = user_units(child.get("x")), user_units(child.get("y"))
            item.text_point = None if x is None or y is None else (x, y)
            item.text_size = user_units(child.get("font-size"))
            item.transformed = item.transformed or item.text_point is None
        out.append(item)
    return out


def parse_svg(svg_path: Path) -> tuple[tuple[float, float], dict[str, ChartAnchor]]:
    """解析 SVG：返回 (viewBox 宽高, {chart_id: ChartAnchor})。"""
    root = ET.parse(svg_path).getroot()
    viewbox = root.get("viewBox")
    width, height = 0.0, 0.0
    if viewbox:
        parts = _LIST_RE.findall(viewbox)
        if len(parts) >= 4:
            width, height = float(parts[2]), float(parts[3])
    if width <= 0 or height <= 0:
        width = user_units(root.get("width")) or 0.0
        height = user_units(root.get("height")) or 0.0

    anchors: dict[str, ChartAnchor] = {}
    for elem in root.iter():
        if local_name(elem.tag) != "g":
            continue
        chart_id = elem.get(CHART_ATTR)
        if chart_id is None:
            continue
        anchor = ChartAnchor(chart_id=str(chart_id))
        for descendant in elem.iter():
            if descendant is elem:
                continue
            if descendant.get(ANCHOR_ATTR) is None:
                continue
            anchor.anchor_count += 1
            anchor.anchor_id = str(descendant.get(ANCHOR_ATTR))
            x, y = user_units(descendant.get("x")) or 0.0, user_units(descendant.get("y")) or 0.0
            w, h = user_units(descendant.get("width")), user_units(descendant.get("height"))
            if w is not None and h is not None:
                anchor.rect = (x, y, w, h)
            anchor.rect_fill = descendant.get("fill") or (descendant.get("style") or "").split("fill:")[-1]
            anchor.rect_stroke = descendant.get("stroke")
        anchor.body = _walk_group(elem)
        anchors[str(chart_id)] = anchor
    return (width, height), anchors


def load_spec(spec_path: Path) -> dict:
    """读取 spec JSON；返回原始 dict（结构校验由调用方负责）。"""
    return json.loads(Path(spec_path).read_text(encoding="utf-8"))


def spec_charts(spec: dict) -> list[dict]:
    charts = spec.get("charts") if isinstance(spec, dict) else None
    return [item for item in charts if isinstance(item, dict)] if isinstance(charts, list) else []


def point_in_rect(point: tuple[float, float], rect: tuple[float, float, float, float], tol: float) -> bool:
    x, y, w, h = rect
    px, py = point
    return (x - tol) <= px <= (x + w + tol) and (y - tol) <= py <= (y + h + tol)


def bbox_in_rect(
    bbox: tuple[float, float, float, float], rect: tuple[float, float, float, float], tol: float
) -> bool:
    x0, y0, x1, y1 = bbox
    x, y, w, h = rect
    return (x - tol) <= x0 and (y - tol) <= y0 and x1 <= (x + w + tol) and y1 <= (y + h + tol)


def emu_rect(rect: tuple[float, float, float, float], scale_x: float, scale_y: float) -> tuple[int, int, int, int]:
    """用户单位 → EMU（四舍五入，最小 1 EMU）。"""
    x, y, w, h = rect
    return (
        int(round(x * scale_x)),
        int(round(y * scale_y)),
        max(1, int(round(w * scale_x))),
        max(1, int(round(h * scale_y))),
    )


def uniform_scale(slide_cx: int, slide_cy: int, vb_w: float, vb_h: float) -> tuple[float, float, float]:
    """返回 (scale_x, scale_y, 偏差比)。偏差比 > 1% 时调用方必须放弃注入。"""
    if vb_w <= 0 or vb_h <= 0:
        raise ValueError("SVG viewBox 无效，无法换算")
    scale_x = slide_cx / vb_w
    scale_y = slide_cy / vb_h
    deviation = abs(scale_x - scale_y) / max(scale_x, scale_y)
    return scale_x, scale_y, deviation
