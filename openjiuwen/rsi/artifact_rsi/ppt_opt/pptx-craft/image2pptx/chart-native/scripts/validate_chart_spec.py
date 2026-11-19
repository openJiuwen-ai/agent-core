#!/usr/bin/env python3
"""G1′：chart spec 与 SVG 锚点自洽预检（图片转 PPT 原生图表）。

在 strict SVG 预检之后、svg2pptx 转换之前运行。任何 ERROR 都意味着"该图不要转原生"——
调用方应撤掉该图的 ``data-pptx-chart`` 标注与 spec 条目，让它按形状交付，而不是带着不一致的
spec 继续注入（那样会删掉画好的图却插进一张错的图表）。

判定逻辑见 chart_spec_checks.py；本文件只做编排、输出与退出码。

Usage:
    python3 scripts/validate_chart_spec.py --svg output.svg --spec output.chart.json [--json]
                                           [--strict] [--strict-geometry]

Exit codes:
    0  无 ERROR（可能有 INFO）
    1  存在 ERROR（或 --strict 下的 WARNING）
    2  参数/文件/JSON 解析错误
    3  仅 WARNING（非 --strict 时不算失败）
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from dataclasses import asdict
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


_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.append(_SCRIPTS_DIR)
import chart_spec as cs  # noqa: E402
from chart_spec import Finding  # noqa: E402
from chart_spec_checks import check_foreign_content, check_spec_chart  # noqa: E402

logger = logging.getLogger(__name__)


def validate(svg_path: Path, spec_path: Path, strict_geometry: bool) -> list[Finding]:
    findings: list[Finding] = []
    try:
        viewbox, anchors = cs.parse_svg(svg_path)
    except (OSError, ET.ParseError) as exc:
        return [Finding("ERROR", "svg-invalid", f"SVG 解析失败：{exc}")]
    try:
        spec = cs.load_spec(spec_path)
    except (OSError, json.JSONDecodeError) as exc:
        return [Finding("ERROR", "spec-invalid", f"spec 解析失败：{exc}")]
    if not isinstance(spec, dict):
        return [Finding("ERROR", "spec-invalid", "spec 根节点必须是对象")]
    if spec.get("version") not in (None, 1):
        findings.append(Finding("WARNING", "spec-version", f"version={spec.get('version')!r} 未识别，按 1 处理"))

    charts = cs.spec_charts(spec)
    if not charts:
        findings.append(Finding("ERROR", "spec-empty", "spec.charts 为空：要么补上图条目，要么撤掉 SVG 标注"))

    check_foreign_content(svg_path, anchors, viewbox, findings)

    seen: set[str] = set()
    consumed: set[str] = set()
    for index, chart in enumerate(charts):
        anchor_id = check_spec_chart(
            chart, index, anchors, viewbox, findings, strict_geometry, spec.get("source"),
        )
        if anchor_id:
            if anchor_id in seen:
                findings.append(Finding(
                    "ERROR", "chart-anchor-duplicate", f"anchor={anchor_id!r} 在 spec 中重复", _chart_label(chart, index),
                ))
            seen.add(anchor_id)
            consumed.add(anchor_id)
    for anchor_id in anchors:
        if anchor_id not in consumed:
            findings.append(Finding(
                "ERROR", "chart-spec-missing",
                f"SVG 里 data-pptx-chart=\"{anchor_id}\" 没有对应的 spec 条目", f"anchor={anchor_id}",
            ))
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="G1′: chart spec ↔ SVG 自洽预检")
    parser.add_argument("--svg", type=Path, required=True, help="image-to-editable-svg 产出的 SVG")
    parser.add_argument("--spec", type=Path, required=True, help="chart spec sidecar JSON")
    parser.add_argument("--json", action="store_true", help="输出结构化 JSON")
    parser.add_argument("--strict", action="store_true", help="WARNING 也视为失败")
    parser.add_argument("--strict-geometry", action="store_true", help="缺少几何标注即失败")
    args = parser.parse_args(argv)

    if not args.svg.is_file() or not args.spec.is_file():
        logging.basicConfig(level=logging.ERROR, format="%(message)s")
        logger.error("[FAIL] 输入文件不存在：svg=%s spec=%s", args.svg, args.spec)
        return 2

    findings = validate(args.svg, args.spec, args.strict_geometry)
    errors = [f for f in findings if f.level == "ERROR"]
    warnings = [f for f in findings if f.level == "WARNING"]
    report = {
        "svg": str(args.svg),
        "spec": str(args.spec),
        "findings": [asdict(item) for item in findings],
        "summary": {
            "errors": len(errors),
            "warnings": len(warnings),
            "infos": len(findings) - len(errors) - len(warnings),
        },
    }
    if args.json:
        _emit(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for item in findings:
            suffix = f"  [{item.where}]" if item.where else ""
            _emit(f"{item.level} {item.code}  {item.message}{suffix}")
        _emit(f"[{'FAIL' if errors else 'OK'}] errors={len(errors)} warnings={len(warnings)}")

    if errors:
        return 1
    if warnings and args.strict:
        return 1
    return 3 if warnings else 0


if __name__ == "__main__":
    sys.exit(main())
