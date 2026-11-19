#!/usr/bin/env python3
"""Preflight an image2pptx-route SVG: upstream validator + repo-local raster/layer policy.

仓内新增模块（见 ../SKILL.md）。本脚本**不修改**上游 `image-to-editable-svg`
（逐字节副本，禁止改动），只做串联与仓内策略：

1. 调用上游 `scripts/validate_pptx_svg.py` 的全部检查（元素白名单、连接线、marker、
   文本排版、detached arrowhead 等）；
2. 撤回上游把 `<image>` 一律判 ERROR 的策略（上游本意是禁「整图当底图」），改为本仓
   三级口径：**局部有界资产**放行｜**背景层**（满幅栅格垫底 + 上方矢量内容，须声明
   `data-pptx-role="background"` 且登记为 `background-layer`）放行｜**整页保真快照**
   仍只在显式 `--allow-full-canvas-image` 时放行；
3. 追加资产登记校验：本地 `<image>` 必须登记在 `source_image_assets.json` 里，
   否则报 ERROR（源图资产必须可追溯、且已写进 `.watermark-skip.json`）；
4. 追加画布门禁：`--expect-canvas WxH` 断言本页画布等于批次画布；一次传多个 SVG 时
   断言各页画布**逐页相同**（见 svg_canvas.py）；
5. 追加遮罩层门禁：渐变标签放行（转换器转原生 `<a:gradFill>`）、stop 数与
   paint 引用必须可解析（见 svg_gradient.py）。

退出码：``0`` 通过；``1`` 存在 ERROR（``--strict`` 时 WARNING 也算失败）。
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import logging
import sys
import xml.etree.ElementTree as ET
from dataclasses import asdict, replace
from pathlib import Path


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

from asset_registry import (  # noqa: E402
    KIND_BACKGROUND_LAYER,
    REGISTRY_NAME,
    registry_entries,
)
from svg_background import (  # noqa: E402
    BACKGROUND_ROLE,
    BACKGROUND_ROLE_ATTR,
    declared_background_findings,
    is_background_declared,
    is_full_bleed,
    paint_order,
)
from svg_baked_content import baked_content_findings  # noqa: E402
from svg_canvas import canvas_findings, canvas_size, parse_canvas  # noqa: E402
from svg_common import length, local_name, presentation_value  # noqa: E402
from svg_font import font_findings  # noqa: E402
from svg_gradient import filter_convertible_findings, gradient_findings  # noqa: E402

UPSTREAM_RELATIVE = Path("image-to-editable-svg") / "scripts" / "validate_pptx_svg.py"

# 一块栅格覆盖画布这么多，且两个方向各自都不小于该比例时，视为「整图当底图」。
FULL_CANVAS_COVERAGE = 0.90
FULL_CANVAS_MIN_AXIS = 0.85


def load_upstream():
    """Import the upstream validator module from the sibling skill directory."""
    path = Path(__file__).resolve().parents[2] / UPSTREAM_RELATIVE
    if not path.is_file():
        return None, path
    spec = importlib.util.spec_from_file_location("validate_pptx_svg_upstream", path)
    if spec is None or spec.loader is None:
        return None, path
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module, path


def raster_findings(
    module,
    svg_path: Path,
    allow_full_canvas_image: bool,
    registry_path: Path | None,
    skip_asset_registry: bool,
) -> list:
    """Return repo-local findings for ``<image>`` elements, registration, and background layers."""

    def make(level: str, code: str, message: str, element: str | None = None):
        return module.Finding(level, code, message, element)

    try:
        root = ET.parse(svg_path).getroot()
    except (ET.ParseError, OSError) as exc:
        return [make("ERROR", "invalid-xml", str(exc))]

    parents = {child: parent for parent in root.iter() for child in parent}
    canvas_width, canvas_height = canvas_size(root)
    canvas_area = canvas_width * canvas_height

    images = [element for element in root.iter() if local_name(element.tag) == "image"]
    if not images:
        return []

    registered: dict[str, dict] = {}
    if not skip_asset_registry:
        if registry_path is None:
            registry_path = svg_path.parent / REGISTRY_NAME
        try:
            loaded = registry_entries(registry_path)
        except (OSError, ValueError) as exc:
            return [make("ERROR", "invalid-registry", str(exc), registry_path.name)]
        if loaded is None:
            return [make(
                "ERROR",
                "missing-asset-registry",
                f"SVG 含 <image> 但没有资产登记表；先跑 source-assets/scripts/crop_source_asset.py 生成 {REGISTRY_NAME}",
                registry_path.name,
            )]
        registered = loaded

    registered_paths = {(svg_path.parent / relative).resolve() for relative in registered}
    findings: list = []
    declared: list[tuple[ET.Element, str]] = []
    policy_note = (
        "上游把 <image> 一律判 ERROR 的策略已由 image2pptx 路由接管：局部有界资产与"
        "已声明的背景层放行，未声明的整图垫底仍拒绝（见 source-assets/SKILL.md）"
    )

    for index, element in enumerate(images):
        label = f"image#{element.get('id')}" if element.get("id") else f"image[{index}]"
        href = element.get("href") or element.get("{http://www.w3.org/1999/xlink}href")
        parent = parents.get(element)
        nested = parent is not None and local_name(parent.tag) == "svg" and parent is not root
        is_background = is_background_declared(element)

        if not href:
            findings.append(make("ERROR", "image-missing-href", "<image> 必须有 href/xlink:href", label))
            continue
        if href.startswith(("http://", "https://", "//")):
            findings.append(make(
                "ERROR", "image-remote-href",
                "远程 http(s) 图片无法随 PPTX 打包；先下载到本地再引用",
                label,
            ))
            continue
        if href.startswith("data:"):
            findings.append(make(
                "WARNING", "image-inline-data-uri",
                "内联 data: URI 会撑大 SVG 且无法做资产登记；改用 crop_source_asset.py 落成文件",
                label,
            ))

        width = length(element.get("width"), canvas_width)
        height = length(element.get("height"), canvas_height)
        degenerate = width is None or height is None or width <= 0 or height <= 0
        if degenerate:
            findings.append(make(
                "ERROR", "degenerate-image",
                f"<image> 的 width/height 必须是正数，实际 {element.get('width')}x{element.get('height')}",
                label,
            ))
            continue

        if element.get("transform") and not nested:
            findings.append(make(
                "ERROR", "transformed-image",
                "把 <image> 放在最终坐标上，不要用 transform（转换器不还原 image 的 transform）",
                label,
            ))

        opacity = presentation_value(element, "opacity")
        if opacity is not None and opacity.strip() not in ("", "1", "1.0"):
            findings.append(make(
                "ERROR", "image-opacity-unsupported",
                f"<image> 的 opacity={opacity!r} 会被转换器**静默丢弃**（不产生 <a:alphaModFix>），"
                "半透明栅格会变成不透明。遮罩层请改用矢量 <rect fill=\"url(#grad)\"> + stop-opacity",
                label,
            ))

        origin_x = length(element.get("x"), canvas_width) or 0.0
        origin_y = length(element.get("y"), canvas_height) or 0.0
        full_bleed = not nested and is_full_bleed(
            origin_x, origin_y, width, height, (canvas_width, canvas_height)
        )

        if is_background:
            declared.append((element, label))
            if not full_bleed:
                findings.append(make(
                    "ERROR", "background-layer-not-full-bleed",
                    f"背景层必须满幅：x={origin_x:g} y={origin_y:g} "
                    f"width={width:g} height={height:g} 未覆盖画布 {canvas_width:g}x{canvas_height:g}；"
                    "不满幅会在幻灯片上留下未覆盖的边条",
                    label,
                ))
        elif not nested and canvas_area > 0 and not allow_full_canvas_image:
            coverage = (width * height) / canvas_area
            min_axis = min(width / canvas_width, height / canvas_height) if canvas_width and canvas_height else 0.0
            if coverage >= FULL_CANVAS_COVERAGE and min_axis >= FULL_CANVAS_MIN_AXIS:
                findings.append(make(
                    "ERROR", "full-canvas-image",
                    f"栅格覆盖画布 {coverage:.0%}：这是「整图当底图」。两条合法通道——"
                    f'(1) 源图底色本身是照片/渐变图：用 --kind {KIND_BACKGROUND_LAYER} 抽取并声明 '
                    f'{BACKGROUND_ROLE_ATTR}="{BACKGROUND_ROLE}"（满幅垫底，其余内容照旧矢量重建）；'
                    "(2) 用户显式要求保真快照：--allow-full-canvas-image 并在交付报告里写明不可编辑。"
                    "都不满足请只裁出内嵌图区域再回插",
                    label,
                ))

        if href.startswith("data:"):
            continue
        target = (svg_path.parent / href).resolve()
        if not target.is_file():
            findings.append(make("ERROR", "image-file-not-found", f"{href} 不存在（相对 SVG 目录解析）", label))
            continue

        if not skip_asset_registry and target not in registered_paths:
            findings.append(make(
                "ERROR", "unregistered-image-asset",
                f"{href} 未登记进 {REGISTRY_NAME}；先跑 crop_source_asset.py，不要手写 SVG 引用未登记的图",
                label,
            ))

    if len(declared) > 1:
        findings.append(make(
            "ERROR",
            "multiple-background-layers",
            f"一页只能有一个背景层，实际声明了 {len(declared)} 个（{', '.join(label for _e, label in declared)}）",
            declared[1][1],
        ))

    if len(declared) == 1:
        element, label = declared[0]
        findings += declared_background_findings(
            module, element, label, paint_order(root, parents), registered, skip_asset_registry
        )
        findings.append(make(
            "INFO",
            "background-layer-accepted",
            f"{label} 作为背景层放行（满幅栅格垫底 + 上方矢量内容）；交付报告须在「图片策略」里写明本页用了背景层",
        ))

    findings.append(make(
        "INFO",
        "raster-policy-repo",
        f"{policy_note}；checked {len(images)} <image>, registered {len(registered)} asset(s)",
    ))
    return findings


def main() -> int:
    """Run the route preflight."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("svgs", type=Path, nargs="+", metavar="SVG", help="待预检的 SVG；传多个即做跨页画布一致性检查")
    parser.add_argument("--strict", action="store_true", help="WARNING 也算失败")
    parser.add_argument("--json", action="store_true", help="输出结构化 JSON")
    parser.add_argument("--expect-canvas", metavar="WxH", help="断言每页画布等于批次画布（合并模式由 Main Agent 下发）")
    parser.add_argument("--asset-registry", type=Path, help=f"资产登记表路径（缺省用 SVG 同目录的 {REGISTRY_NAME}）")
    parser.add_argument("--skip-asset-registry", action="store_true", help="不要求 <image> 已登记（仅限导入/图标类场景）")
    parser.add_argument("--allow-full-canvas-image", action="store_true", help="允许整画布栅格（用户显式要求保真快照时）")
    args = parser.parse_args()

    module, upstream_path = load_upstream()
    if module is None:
        _emit(f"[FAIL] upstream-validator-missing: 找不到上游预检脚本 {upstream_path}", error=True)
        return 1

    missing = [path for path in args.svgs if not path.is_file()]
    if missing:
        _emit(f"[FAIL] svg-not-found: {', '.join(str(path) for path in missing)}", error=True)
        return 1

    expected = None
    if args.expect_canvas:
        expected = parse_canvas(args.expect_canvas)
        if expected is None:
            _emit(f"[FAIL] invalid-expect-canvas: 期望 WxH（如 2522x1440），实际 {args.expect_canvas}", error=True)
            return 1

    multi = len(args.svgs) > 1
    findings: list = []
    for svg_path in args.svgs:
        upstream, withdrawn = filter_convertible_findings(
            [item for item in module.validate(svg_path) if item.code != "high-risk-image"]
        )
        per_file = upstream
        if withdrawn:
            per_file.append(module.Finding(
                "INFO",
                "gradient-tags-withdrawn",
                f"撤回 {withdrawn} 条渐变标签的 unsupported-element：linearGradient/radialGradient/stop "
                "由转换器转原生 <a:gradFill>（见 svg_gradient.py）",
            ))
        per_file += raster_findings(
            module,
            svg_path,
            allow_full_canvas_image=args.allow_full_canvas_image,
            registry_path=args.asset_registry,
            skip_asset_registry=args.skip_asset_registry,
        )
        per_file += gradient_findings(module, svg_path)
        per_file += font_findings(module, svg_path)
        per_file += baked_content_findings(
            module,
            svg_path,
            registry_path=args.asset_registry,
            skip_registry=args.skip_asset_registry,
        )
        if multi:
            per_file = [replace(item, message=f"[{svg_path.name}] {item.message}") for item in per_file]
        findings += per_file
    findings += canvas_findings(module, list(args.svgs), expected)

    if args.json:
        _emit(json.dumps([asdict(item) for item in findings], ensure_ascii=False, indent=2))
    else:
        for item in findings:
            location = f" ({item.element})" if item.element else ""
            _emit(f"{item.level:<7} {item.code}: {item.message}{location}")

    has_errors = any(item.level == "ERROR" for item in findings)
    has_warnings = any(item.level == "WARNING" for item in findings)
    return 1 if has_errors or (args.strict and has_warnings) else 0


if __name__ == "__main__":
    sys.exit(main())
