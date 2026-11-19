#!/usr/bin/env python3
"""Verify source assets on disk, their registry entries, and the SVGs that reference them.

仓内新增模块（见 ../SKILL.md）。两种用法：

- 被 `crop_source_asset.py --verify` 调用；
- 单独运行：

  ```bash
  python3 verify_assets.py --output-dir {output_dir} [--svg output-1.svg ...] [--strict]
  ```

退出码：``0`` 通过；``1`` 存在 ERROR（``--strict`` 时 WARNING 也算失败）。
"""

from __future__ import annotations

import argparse
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.append(_SCRIPTS_DIR)

from asset_registry import (  # noqa: E402
    ASSET_DIR,
    ASSET_KINDS,
    KIND_BACKGROUND_LAYER,
    REGISTRY_NAME,
    WATERMARK_SKIP_NAME,
    Finding,
    asset_kind,
    emit_findings,
    image_size,
    read_json,
)


def background_region_mismatch(entry: dict) -> tuple | None:
    """Return ``(x, y, width, height)`` when a background layer is not the whole source."""
    provenance = entry.get("provenance")
    if not isinstance(provenance, dict):
        return None
    region = provenance.get("region")
    if not isinstance(region, dict):
        return None
    source = (provenance.get("sourceWidth"), provenance.get("sourceHeight"))
    actual = tuple(region.get(key) for key in ("x", "y", "width", "height"))
    if actual != (0, 0, source[0], source[1]):
        return actual
    return None


def svg_image_hrefs(svg_path: Path) -> list[str]:
    """Return every ``<image>`` href referenced by one SVG."""
    root = ET.parse(svg_path).getroot()
    hrefs: list[str] = []
    for element in root.iter():
        if element.tag.rsplit("}", 1)[-1] != "image":
            continue
        href = element.get("href") or element.get("{http://www.w3.org/1999/xlink}href") or ""
        hrefs.append(href)
    return hrefs


def registered_entries(output_dir: Path) -> dict[str, Path]:
    """Return ``{relative path: absolute path}`` for every registered asset."""
    payload = read_json(output_dir / REGISTRY_NAME) or {}
    entries: dict[str, Path] = {}
    for item in payload.get("images", []):
        if isinstance(item, dict) and item.get("path"):
            entries[str(item["path"])] = (output_dir / str(item["path"])).resolve()
    return entries


def erased_region_findings(entry: dict, asset_id: str, output_dir: Path, relative: str) -> list[Finding]:
    """Validate ``provenance.erasedRegions`` shape and bounds (the erase audit trail)."""
    provenance = entry.get("provenance")
    if not isinstance(provenance, dict):
        return []
    erased = provenance.get("erasedRegions")
    if erased in (None, []):
        return []
    if not isinstance(erased, list):
        return [Finding("ERROR", "invalid-erased-regions", f"{asset_id} 的 erasedRegions 必须是数组", asset_id)]
    width = int(entry.get("width") or 0)
    height = int(entry.get("height") or 0)
    findings: list[Finding] = []
    for index, region in enumerate(erased):
        if not isinstance(region, dict):
            findings.append(Finding(
                "ERROR", "invalid-erased-region", f"{asset_id} 的 erasedRegions[{index}] 必须是 object", asset_id,
            ))
            continue
        values = tuple(region.get(key) for key in ("x", "y", "width", "height"))
        if any(not isinstance(value, int) for value in values) or values[2] <= 0 or values[3] <= 0:
            findings.append(Finding(
                "ERROR", "invalid-erased-region",
                f"{asset_id} 的 erasedRegions[{index}] 不是 x,y,width,height（宽高须为正）", asset_id,
            ))
            continue
        x, y, box_width, box_height = values
        outside_asset = (
            x < 0
            or y < 0
            or (width and x + box_width > width)
            or (height and y + box_height > height)
        )
        if outside_asset:
            findings.append(Finding(
                "ERROR", "erased-region-out-of-bounds",
                f"{asset_id} 的 erasedRegions[{index}] {values} 超出资产 {width}x{height}", asset_id,
            ))
    if not any(item.level == "ERROR" for item in findings):
        findings.append(Finding(
            "INFO", "erased-regions-checked",
            f"{asset_id}：抹除登记 {len(erased)} 处，格式与范围校验完成", asset_id,
        ))
    return findings


def verify(output_dir: Path, svg_paths: list[Path], strict: bool) -> tuple[list[Finding], int]:
    """Check registry ↔ disk consistency and SVG href coverage."""
    findings: list[Finding] = []
    registry_path = output_dir / REGISTRY_NAME
    try:
        registry = read_json(registry_path)
    except ValueError as exc:
        return [Finding("ERROR", "invalid-registry", str(exc), registry_path.name)], 1

    if registry is None:
        findings.append(Finding(
            "ERROR", "missing-registry", "资产登记表不存在，先跑 crop_source_asset.py", registry_path.name,
        ))
        registry = {"images": []}

    registered: dict[str, Path] = {}
    for entry in registry.get("images", []):
        if not isinstance(entry, dict):
            findings.append(Finding("ERROR", "invalid-registry-entry", "登记条目必须是 JSON object", REGISTRY_NAME))
            continue
        relative = str(entry.get("path", ""))
        asset_id = str(entry.get("id", ""))
        if not relative:
            findings.append(Finding("ERROR", "missing-asset-path", f"{asset_id} 缺少 path", asset_id))
            continue
        absolute = (output_dir / relative).resolve()
        if output_dir.resolve() not in absolute.parents:
            findings.append(Finding("ERROR", "asset-path-outside-output-dir", f"{relative} 落在输出目录之外", asset_id))
            continue
        registered[relative] = absolute
        kind = asset_kind(entry)
        if kind not in ASSET_KINDS:
            findings.append(Finding(
                "ERROR",
                "unknown-asset-kind",
                f"{asset_id} 的 provenance.kind={kind!r} 不是已知角色（{', '.join(ASSET_KINDS)}）",
                asset_id,
            ))
        if kind == KIND_BACKGROUND_LAYER:
            mismatch = background_region_mismatch(entry)
            if mismatch is not None:
                findings.append(Finding(
                    "ERROR",
                    "background-layer-region-mismatch",
                    f"{asset_id} 登记为背景层，但 region={mismatch} 不等于整幅源图；"
                    "背景层必须满幅，否则幻灯片上会留下未覆盖的边条",
                    asset_id,
                ))
        if not absolute.is_file():
            findings.append(Finding("ERROR", "asset-file-missing", f"{relative} 不存在", asset_id))
            continue
        findings.extend(erased_region_findings(entry, asset_id, output_dir, relative))
        if entry.get("width") and entry.get("height"):
            actual = image_size(absolute)
            if actual != (int(entry["width"]), int(entry["height"])):
                findings.append(Finding(
                    "ERROR",
                    "asset-dimension-mismatch",
                    f"{relative} 实际 {actual[0]}x{actual[1]}，登记为 {entry['width']}x{entry['height']}",
                    asset_id,
                ))
        if entry.get("bytes") and absolute.stat().st_size != int(entry["bytes"]):
            findings.append(Finding("WARNING", "asset-bytes-drift", f"{relative} 字节数与登记不一致", asset_id))

    try:
        watermark = read_json(output_dir / WATERMARK_SKIP_NAME) or {"paths": []}
    except ValueError as exc:
        findings.append(Finding("ERROR", "invalid-watermark-skip", str(exc), WATERMARK_SKIP_NAME))
        watermark = {"paths": []}
    watermark_paths = {str(item) for item in watermark.get("paths", []) if isinstance(item, str)}
    for relative, absolute in registered.items():
        if str(absolute) not in watermark_paths:
            findings.append(Finding(
                "WARNING", "watermark-skip-missing", f"{relative} 未登记进 {WATERMARK_SKIP_NAME}", relative,
            ))

    checked = svg_paths or sorted(output_dir.glob("*.svg"))
    registered_paths = {str(path) for path in registered.values()}
    for svg_path in checked:
        if not svg_path.is_file():
            findings.append(Finding("ERROR", "svg-not-found", "SVG 不存在", str(svg_path)))
            continue
        try:
            hrefs = svg_image_hrefs(svg_path)
        except ET.ParseError as exc:
            findings.append(Finding("ERROR", "invalid-svg", str(exc), svg_path.name))
            continue
        for href in hrefs:
            if not href or href.startswith(("http://", "https://", "//", "data:")):
                continue
            target = (svg_path.parent / href).resolve()
            if not target.is_file():
                findings.append(Finding("ERROR", "image-file-not-found", f"{href} 不存在", svg_path.name))
            elif str(target) not in registered_paths:
                findings.append(Finding(
                    "ERROR", "unregistered-image-asset", f"{href} 未登记进 {REGISTRY_NAME}", svg_path.name,
                ))

    findings.append(Finding(
        "INFO", "summary", f"Checked {len(registered)} registered asset(s) and {len(checked)} SVG file(s).",
    ))
    has_errors = any(item.level == "ERROR" for item in findings)
    has_warnings = any(item.level == "WARNING" for item in findings)
    return findings, 1 if has_errors or (strict and has_warnings) else 0


def main() -> int:
    """Run the standalone asset verifier."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--output-dir", type=Path, required=True, help="会话 {output_dir}")
    parser.add_argument("--svg", type=Path, action="append", default=[], help="要一并检查的 SVG，可重复")
    parser.add_argument("--strict", action="store_true", help="WARNING 也算失败")
    parser.add_argument("--json", action="store_true", help="输出结构化 JSON")
    args = parser.parse_args()

    findings, code = verify(args.output_dir, args.svg, args.strict)
    emit_findings(findings, args.json)
    return code


if __name__ == "__main__":
    sys.exit(main())
