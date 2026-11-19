#!/usr/bin/env python3
"""G3′：把 SVG 里标注出来的图表区域替换为原生 PowerPoint 图表。

输入是 svg2pptx 刚产出的**单页** pptx（组页之前按图执行），以及同一张图的 SVG 与 chart spec。
脚本会：

1. 由 SVG viewBox 与 slide 尺寸换算用户单位 → EMU（两轴比例不一致则拒绝执行）；
2. 递归遍历 spTree（累加组变换），找出**完全落在锚点矩形内**的形状，删除它们；
3. 在同一矩形上用 python-pptx 插入原生图表（``ppt/charts/chartN.xml`` + 内嵌工作簿），
   按 spec 还原配色、轴范围、单位、数据标签、图例、字体；
4. 断言锚点矩形之外的形状清单（类型+名称+坐标尺寸）注入前后逐条一致；不一致则整批不写盘。

Usage:
    python3 scripts/inject_native_charts.py --pptx output.pptx --svg output.svg \\
        --spec output.chart.json [--out output.pptx] [--json] [--dry-run]

Exit codes:
    0  全部已注入
    3  部分或全部被跳过（产物仍可用，见 skipped 原因）
    1  未执行注入（不写盘，调用方保留注入前产物）
    2  参数/输入错误
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import tempfile
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET


def _emit(message: str, *, error: bool = False) -> None:
    """CLI 输出统一走 logging（G.LOG.02）；每次调用重绑当前 sys 流，保持 print 的语义。"""
    cli_logger = logging.getLogger("pptx-craft.cli")
    if not cli_logger.handlers:
        cli_handler = logging.StreamHandler()
        cli_handler.setFormatter(logging.Formatter("%(message)s"))
        cli_logger.addHandler(cli_handler)
        cli_logger.setLevel(logging.INFO)
        cli_logger.propagate = False
    target_stream = sys.stderr if error else sys.stdout
    cli_logger.handlers[0].stream = target_stream
    if error:
        cli_logger.error(message)
    else:
        cli_logger.info(message)


SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.append(str(SCRIPTS_DIR))
import chart_spec as cs  # noqa: E402
import chart_style  # noqa: E402
from pptx_shapes import (  # noqa: E402
    _collect_deletable,
    _count_parts,
    _has_chart_descendant,
    _inventory,
    _shape_id,
    _shape_name,
    _strip_animation_targets,
)


def run(pptx_path: Path, svg_path: Path, spec_path: Path, out_path: Path, dry_run: bool) -> tuple[int, dict]:
    from pptx import Presentation

    report: dict = {
        "status": "failed",
        "pptx": str(pptx_path),
        "svg": str(svg_path),
        "spec": str(spec_path),
        "out": str(out_path),
        "injected": [],
        "skipped": [],
        "warnings": [],
        "checks": {},
    }
    try:
        viewbox, anchors = cs.parse_svg(svg_path)
        spec = cs.load_spec(spec_path)
    except (OSError, json.JSONDecodeError, ET.ParseError) as exc:
        report["error"] = f"输入解析失败：{exc}"
        return 2, report

    prs = Presentation(str(pptx_path))
    slide_count = len(prs.slides)
    report["checks"]["slide_count"] = slide_count
    if slide_count != 1:
        report["error"] = f"本阶段按单页执行（组页之前），当前 deck 有 {slide_count} 页"
        return 2, report

    try:
        scale_x, scale_y, deviation = cs.uniform_scale(
            int(prs.slide_width), int(prs.slide_height), viewbox[0], viewbox[1],
        )
    except ValueError as exc:
        report["error"] = str(exc)
        return 2, report
    report["checks"]["scale_x"] = scale_x
    report["checks"]["scale_y"] = scale_y
    report["checks"]["scale_deviation"] = deviation
    if deviation > 0.01:
        report["error"] = f"viewBox 与 slide 比例不一致（偏差 {deviation:.2%}），拒绝注入"
        return 2, report

    charts = cs.spec_charts(spec)
    if not charts:
        report["error"] = "spec.charts 为空"
        return 2, report

    slide = prs.slides[0]
    sp_tree = slide.shapes.element
    slide_area = int(prs.slide_width) * int(prs.slide_height)
    rects: list[tuple[int, int, int, int]] = []
    prepared: list[tuple[dict, tuple[int, int, int, int], cs.ChartAnchor]] = []
    for chart in charts:
        anchor_id = chart.get("anchor")
        anchor = anchors.get(str(anchor_id)) if anchor_id is not None else None
        if anchor is None or anchor.rect is None:
            report["skipped"].append({"anchor": anchor_id, "reason": "anchor-not-found-in-svg"})
            continue
        rect = cs.emu_rect(anchor.rect, scale_x, scale_y)
        if rect[2] * rect[3] >= 0.95 * slide_area:
            # 防御：锚点覆盖整页时，"锚点内"等价于"整页"，一旦放行会把正文一起删掉
            report["skipped"].append({"anchor": anchor_id, "reason": "anchor-covers-canvas"})
            continue
        rects.append(rect)
        prepared.append((chart, rect, anchor))

    inventory_before = _inventory(sp_tree, rects)
    report["checks"]["shapes_outside_anchors"] = len(inventory_before)

    for chart, rect, anchor in prepared:
        anchor_id = str(chart.get("anchor"))
        deletable, warnings = _collect_deletable(sp_tree, rect)
        report["warnings"].extend(warnings)
        chart_frames = [el for el in deletable if _has_chart_descendant(el)]
        if chart_frames:
            report["skipped"].append({"anchor": anchor_id, "reason": "existing-chart-frame"})
            continue
        if not deletable:
            report["skipped"].append({"anchor": anchor_id, "reason": "anchor-shape-not-found"})
            continue
        removed_ids = {sid for sid in (_shape_id(item) for item in deletable) if sid}
        for element in deletable:
            element.getparent().remove(element)
        stripped = _strip_animation_targets(slide.element, removed_ids)
        if stripped:
            report["warnings"].append(f"animation-targets-removed:{stripped}")
        try:
            chart_data = chart_style.build_data(chart)
            chart_type = chart_style.resolve_chart_type(chart)
            frame = slide.shapes.add_chart(chart_type, *rect, chart_data)
        except (ValueError, KeyError, TypeError) as exc:
            report["skipped"].append({"anchor": anchor_id, "reason": f"add-chart-failed:{exc}"})
            continue
        report["warnings"].extend(chart_style.apply_style(frame.chart, chart))
        report["injected"].append({
            "anchor": anchor_id,
            "type": chart.get("type"),
            "frame": _shape_name(frame.element) or "GraphicFrame",
            "removed_shapes": len(deletable),
        })

    if not report["injected"]:
        report["status"] = "skipped"
        report["checks"]["inventory_unchanged"] = None
        return (3 if report["skipped"] else 1), report

    inventory_after = _inventory(sp_tree, rects)
    unchanged = inventory_after == inventory_before
    report["checks"]["inventory_unchanged"] = unchanged
    if not unchanged:
        report["error"] = "锚点外形状清单发生变化，已中止（不写盘）"
        report["diff"] = {
            "removed": [list(item) for item in inventory_before if item not in inventory_after][:10],
            "added": [list(item) for item in inventory_after if item not in inventory_before][:10],
        }
        return 1, report

    if dry_run:
        report["status"] = "dry-run"
        report["checks"]["chart_parts"] = None
        return (3 if report["skipped"] else 0), report

    out_path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(suffix=".pptx", dir=str(out_path.parent))
    os.close(handle)
    temp_path = Path(temp_name)
    try:
        prs.save(str(temp_path))
        charts_count, embeddings_count = _count_parts(temp_path)
        report["checks"]["chart_parts"] = charts_count
        report["checks"]["embeddings"] = embeddings_count
        if charts_count < len(report["injected"]):
            report["error"] = f"chart 部件数 {charts_count} < 注入数 {len(report['injected'])}"
            return 1, report
        os.replace(temp_path, out_path)
    finally:
        if temp_path.exists():
            temp_path.unlink(missing_ok=True)

    report["status"] = "partial" if report["skipped"] else "ok"
    return (3 if report["skipped"] else 0), report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="G3′: 把标注的图表区域替换为原生 PowerPoint 图表")
    parser.add_argument("--pptx", type=Path, required=True, help="svg2pptx 产出的单页 pptx")
    parser.add_argument("--svg", type=Path, required=True, help="该页的 SVG（锚点来源）")
    parser.add_argument("--spec", type=Path, required=True, help="chart spec sidecar JSON")
    parser.add_argument("--out", type=Path, help="输出路径（缺省原地替换输入 pptx）")
    parser.add_argument("--json", action="store_true", help="输出结构化 JSON")
    parser.add_argument("--dry-run", action="store_true", help="只演练，不写盘")
    args = parser.parse_args(argv)

    for path in (args.pptx, args.svg, args.spec):
        if not path.is_file():
            _emit(f"[FAIL] 输入不存在: {path}", error=True)
            return 2

    out_path = args.out or args.pptx
    exit_code, report = run(args.pptx, args.svg, args.spec, out_path, args.dry_run)
    if args.json:
        _emit(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        if report.get("error"):
            _emit(f"[FAIL] {report['error']}")
        for item in report["injected"]:
            removed = item["removed_shapes"]
            _emit(f"INJECTED anchor={item['anchor']} type={item['type']} removed={removed} frame={item['frame']}")
        for item in report["skipped"]:
            _emit(f"SKIPPED  anchor={item['anchor']} reason={item['reason']}")
        for warning in report["warnings"]:
            _emit(f"WARNING  {warning}")
        checks = report.get("checks", {})
        _emit(f"[{report['status'].upper()}] injected={len(report['injected'])} skipped={len(report['skipped'])} "
              f"charts={checks.get('chart_parts')} outside-shapes={checks.get('shapes_outside_anchors')} "
              f"inventory-unchanged={checks.get('inventory_unchanged')}")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
