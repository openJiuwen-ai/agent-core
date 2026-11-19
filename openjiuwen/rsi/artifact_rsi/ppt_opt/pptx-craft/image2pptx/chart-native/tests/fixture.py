"""测试/演练共用的 SVG + spec 夹具：一张画布上放柱/折线/饼/环四张图。

夹具刻意复刻真实形态：锚点可见、图表本体全部落在锚点内、柱与点带几何标注
（``data-pptx-chart-bar`` / ``data-pptx-chart-point``），文字都显式声明字体、字号与颜色。
"""
from __future__ import annotations

import json
import math
from pathlib import Path

W, H = 1600, 900
FONT = "Microsoft YaHei"
TEXT = "#333333"
AXIS = "#9E9E9E"
ACCENT = "#D95B43"
BLUE = "#1B6AA5"
GOLD = "#F2B441"


def _text(x: float, y: float, value: str, size: int = 14, anchor: str = "middle", fill: str = TEXT) -> str:
    return (
        f'<text x="{x:.1f}" y="{y:.1f}" font-family="{FONT}" font-size="{size}" fill="{fill}" '
        f'text-anchor="{anchor}">{value}</text>'
    )


def _bar_group(bx: float, by: float, bw: float, bh: float, values: list[float], vmax: float, unit: str) -> str:
    px0, px1 = bx + 70, bx + bw - 30
    py0, py1 = by + 30, by + bh - 45
    parts = [f'<g id="chart-1" data-pptx-chart="1">',
             f'<rect data-pptx-chart-anchor="1" x="{bx}" y="{by}" width="{bw}" height="{bh}" '
             f'fill="#FFFFFF" stroke="#D9D9D9" stroke-width="1"/>']
    for i in range(5):
        y = py0 + (py1 - py0) * i / 4
        parts.append(f'<line x1="{px0}" y1="{y:.1f}" x2="{px1}" y2="{y:.1f}" stroke="#E0E0E0" stroke-width="1"/>')
        parts.append(_text(px0 - 10, y + 5, f"{int(vmax * (4 - i) / 4)}", 12, "end"))
    parts.append(f'<line x1="{px0}" y1="{py0}" x2="{px0}" y2="{py1}" stroke="{AXIS}" stroke-width="1"/>')
    slot = (px1 - px0) / len(values)
    for index, value in enumerate(values):
        bar_h = (value / vmax) * (py1 - py0)
        x = px0 + slot * index + slot * 0.25
        w = slot * 0.5
        parts.append(
            f'<rect data-pptx-chart-bar="0:{index}" x="{x:.1f}" y="{py1 - bar_h:.1f}" width="{w:.1f}" '
            f'height="{bar_h:.1f}" fill="{ACCENT}" stroke="none"/>'
        )
        parts.append(_text(x + w / 2, py1 - bar_h - 8, f"{value:g}", 12))
        parts.append(_text(x + w / 2, py1 + 22, chr(ord("A") + index), 12))
    parts.append(_text(bx + 12, py0 - 10, unit, 12, "start"))
    parts.append("</g>")
    return "\n  ".join(parts)


def _line_group(bx: float, by: float, bw: float, bh: float, values: list[float], vmax: float, unit: str) -> str:
    px0, px1 = bx + 70, bx + bw - 30
    py0, py1 = by + 30, by + bh - 45
    parts = [f'<g id="chart-2" data-pptx-chart="2">',
             f'<rect data-pptx-chart-anchor="2" x="{bx}" y="{by}" width="{bw}" height="{bh}" '
             f'fill="#FFFFFF" stroke="#D9D9D9" stroke-width="1"/>']
    for i in range(5):
        y = py0 + (py1 - py0) * i / 4
        parts.append(f'<line x1="{px0}" y1="{y:.1f}" x2="{px1}" y2="{y:.1f}" stroke="#E0E0E0" stroke-width="1"/>')
        parts.append(_text(px0 - 10, y + 5, f"{int(vmax * (4 - i) / 4)}", 12, "end"))
    parts.append(f'<line x1="{px0}" y1="{py0}" x2="{px0}" y2="{py1}" stroke="{AXIS}" stroke-width="1"/>')
    slot = (px1 - px0) / (len(values) - 1)
    coords = []
    for index, value in enumerate(values):
        x = px0 + slot * index
        y = py1 - (value / vmax) * (py1 - py0)
        coords.append((x, y))
    points = " ".join(f"{x:.1f},{y:.1f}" for x, y in coords)
    parts.append(f'<polyline points="{points}" fill="none" stroke="{BLUE}" stroke-width="2"/>')
    for index, (x, y) in enumerate(coords):
        parts.append(f'<circle data-pptx-chart-point="0:{index}" cx="{x:.1f}" cy="{y:.1f}" '
                     f'r="4" fill="{BLUE}" stroke="none"/>')
        parts.append(_text(x, py1 + 22, chr(ord("A") + index), 12))
    parts.append(_text(bx + 12, py0 - 10, unit, 12, "start"))
    parts.append("</g>")
    return "\n  ".join(parts)


def _wedge(cx: float, cy: float, r_out: float, r_in: float, start: float, end: float) -> str:
    steps = 4
    outer, inner = [], []
    for step in range(steps + 1):
        angle = start + (end - start) * step / steps
        outer.append((cx + r_out * math.cos(angle), cy + r_out * math.sin(angle)))
        if r_in > 0:
            inner.append((cx + r_in * math.cos(angle), cy + r_in * math.sin(angle)))
    if r_in <= 0:
        pts = [(cx, cy)] + outer
    else:
        pts = outer + list(reversed(inner))
    return " ".join(f"{x:.1f},{y:.1f}" for x, y in pts)


def _pie_group(bx: float, by: float, bw: float, bh: float, values: list[float], labels: list[str],
               colors: list[str], doughnut: bool, chart_id: str, anchor_id: str) -> str:
    cx, cy = bx + bw * 0.33, by + bh / 2
    r_out = min(bh / 2 - 30, bw * 0.28)
    r_in = r_out * 0.45 if doughnut else 0.0
    total = sum(values)
    parts = [f'<g id="chart-{chart_id}" data-pptx-chart="{anchor_id}">',
             f'<rect data-pptx-chart-anchor="{anchor_id}" x="{bx}" y="{by}" width="{bw}" height="{bh}" '
             f'fill="#FFFFFF" stroke="#D9D9D9" stroke-width="1"/>']
    angle = -math.pi / 2
    for index, value in enumerate(values):
        span = 2 * math.pi * value / total
        points = _wedge(cx, cy, r_out, r_in, angle, angle + span)
        parts.append(f'<polygon points="{points}" fill="{colors[index]}" stroke="none"/>')
        angle += span
    if doughnut:
        legend_x = bx + bw * 0.62
        for index, label in enumerate(labels):
            y = by + 50 + index * 34
            parts.append(
                f'<rect x="{legend_x:.1f}" y="{y:.1f}" width="14" height="14" fill="{colors[index]}" stroke="none"/>'
            )
            parts.append(_text(legend_x + 24, y + 12, label, 13, "start"))
    parts.append("</g>")
    return "\n  ".join(parts)


def build(tmp_dir: Path) -> tuple[Path, Path]:
    """生成 fixture.svg 与 fixture.chart.json，返回两个路径。"""
    bar_values = [120, 200, 150, 260]
    line_values = [10, 40, 25, 55]
    pie_values = [30, 45, 25]
    pie_labels = ["甲", "乙", "丙"]
    pie_colors = [ACCENT, BLUE, GOLD]

    svg = f'''<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}">
  <rect x="0" y="0" width="{W}" height="{H}" fill="#FFFFFF" stroke="none"/>
  <text x="60" y="52" font-family="{FONT}" font-size="28" fill="#1E1E1E" text-anchor="start">原生图表夹具</text>
  <text x="60" y="82" font-family="{FONT}" font-size="14" fill="#5A5A5A" text-anchor="start">柱 / 折线 / 饼 / 环</text>
  {_bar_group(60, 110, 700, 320, bar_values, 300, "万台")}
  {_line_group(840, 110, 700, 320, line_values, 60, "万辆")}
  {_pie_group(60, 470, 700, 360, pie_values, pie_labels, pie_colors, False, "3", "3")}
  {_pie_group(840, 470, 700, 360, pie_values, pie_labels, pie_colors, True, "4", "4")}
</svg>
'''
    spec = {
        "version": 1,
        "source": "geometry",
        "charts": [
            {
                "anchor": "1", "type": "bar", "grouping": "clustered", "orientation": "vertical",
                "categories": ["A", "B", "C", "D"],
                "series": [{"name": "销量", "values": bar_values}],
                "axis": {"unit": "万台", "min": 0, "max": 300},
                "colors": [ACCENT],
                "labels": {"show": True, "numberFormat": "General", "fontSize": 9},
                "legend": {"show": False},
                "grid": {"value": True},
            },
            {
                "anchor": "2", "type": "line",
                "categories": ["A", "B", "C", "D"],
                "series": [{"name": "增速", "values": line_values}],
                "axis": {"unit": "万辆", "min": 0, "max": 60},
                "colors": [BLUE],
                "labels": {"show": False},
                "legend": {"show": False},
                "grid": {"value": True},
            },
            {
                "anchor": "3", "type": "pie",
                "categories": pie_labels,
                "series": [{"name": "占比", "values": pie_values}],
                "colors": pie_colors,
                "labels": {"show": True, "numberFormat": "General", "position": "bestFit", "fontSize": 9},
                "legend": {"show": True, "position": "right"},
            },
            {
                "anchor": "4", "type": "doughnut",
                "categories": pie_labels,
                "series": [{"name": "占比", "values": pie_values}],
                "colors": pie_colors,
                "labels": {"show": True, "numberFormat": "General", "position": "bestFit", "fontSize": 9},
                "legend": {"show": True, "position": "right"},
            },
        ],
    }
    svg_path = tmp_dir / "fixture.svg"
    spec_path = tmp_dir / "fixture.chart.json"
    svg_path.write_text(svg, encoding="utf-8")
    spec_path.write_text(json.dumps(spec, ensure_ascii=False, indent=2), encoding="utf-8")
    return svg_path, spec_path
