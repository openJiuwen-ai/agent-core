#!/usr/bin/env python3
"""底图烘焙内容碰撞门禁 for the image2pptx route.

仓内新增模块（见 ../SKILL.md）。背景层解决的「照片底色还原不了」问题，会引入一个新的
失败模式：**源图本身就是一张渲染完成的成品页时，底图里已经烘死了本页要矢量重建的文字与
色块**。垫底 + 重画 = 每个字出现两遍；而且底图那份删不掉，用户改字时旧字仍在（交付物
实际上不可编辑）。

一次真实事故（`officeclaw` 会话 `20261023153651`）：源图是幻灯片封面截图，模型把整张
源图当背景层，又在上面重画了标签/主标题/副标题/页脚，副标题的双影在原生渲染尺度下
清晰可见；而 VQA 复核给出的结论是「无重叠、无重影」——**验收不能只靠 VQA**。

本模块把该判断做成确定性检查：SVG 里每个绘制元素必须用 `data-pptx-source-bbox="x,y,w,h"`
声明它在**源图像素**里的占位矩形（这正是模型测量文字位置时本来就有的数据），随后在背景层
资产上直接测量：该矩形内「与元素填充同色的像素占比」是否显著高于**四周环形区域的基线**。
偏高即说明底图里还有同色内容 → 报错并要求用 `crop_source_asset.py --erase-region` 抹掉。

「绘制元素」与「它的颜色」都按**转换器的真实口径**判定，否则门禁会假绿：

- 颜色取值走 `svg_common.inherited_value()`——元素属性、`style=""`、`<style>` 里的简单
  类/标签规则、以及从父级 `<g fill=...>` 的继承都算；都没写时转换器按 SVG 默认**黑色**
  填充（`drawingml_styles.build_fill_xml`），所以也按黑色判；
- `fill="none"` 且 `stroke="none"` 的元素确实不绘制，不要求占位矩形（避免误报）；
- `defs`/`clipPath`/`mask`/`marker`/`symbol`/`pattern`/渐变体内的元素不落在画布上，不检查；
- 渐变/pattern/`currentColor` 填充无法按纯色比对像素，报 `baked-content-unmeasurable`
  INFO 明示「这一处没测」，不静默放过。

阈值在真实底图上校准过（同一张成品页）：

| 样本 | 矩形内占比 | 四周基线 | 差 |
| --- | --- | --- | --- |
| 主标题白字 / 副标题白字 / 页脚浅灰字 | 0.38 / 0.24 / 0.20 | 0.00 | ≥ 0.20 |
| 红标签矩形 / 红色装饰线 | 0.85 / 0.53 | 0.08 / 0.00 | ≥ 0.45 |
| 干净照片区 / 明亮菜单屏（对照组） | 0.00 / 0.00 | 0.00 | 0.00 |
| 抹除之后的同一批区域 | 0.00 | 0.00 | 0.00 |

即碰撞样本与干净样本之间是 0.20 vs 0.00 的分离，阈值取 0.12 留足余量。
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

from asset_registry import REGISTRY_NAME, registry_entries  # noqa: E402
from svg_background import BACKGROUND_ROLE, BACKGROUND_ROLE_ATTR  # noqa: E402
from svg_canvas import canvas_size  # noqa: E402
from svg_common import (  # noqa: E402
    first_color,
    inherited_value,
    is_paint,
    local_name,
    style_rules,
)

SOURCE_BBOX_ATTR = "data-pptx-source-bbox"
# 会在幻灯片上「画东西」且能取到实心颜色的元素；取不到实心色（渐变/无填充）时跳过像素判定。
PAINT_TAGS = frozenset({"rect", "path", "circle", "ellipse", "polygon", "polyline", "line", "text"})
NON_PAINT_TAGS = frozenset({"defs", "title", "desc", "metadata", "style", "svg", "image"})
# 定义体里的元素不落在画布上（箭头 marker、剪裁路径、渐变模板…），不要求占位矩形。
DEFINITION_TAGS = frozenset(
    {"defs", "clipPath", "mask", "marker", "symbol", "pattern", "linearGradient", "radialGradient", "filter"}
)
# 这些标签在没写 fill 时由转换器按 SVG 默认黑色填充（`build_fill_xml`），因此也算「绘制」；
# `<line>` 没有填充面，只由 stroke 决定是否绘制，故不在其中。
DEFAULT_FILL_TAGS = frozenset({"rect", "path", "circle", "ellipse", "polygon", "polyline", "text"})
# 碰撞判据与容差（见模块 docstring 的校准表）。
COLLISION_MIN_INSIDE = 0.12
COLLISION_MIN_DELTA = 0.10
COLOR_TOLERANCE = 60
BBOX_TOLERANCE = 2


def parse_bbox(value: str | None) -> tuple[int, int, int, int] | None:
    """Parse ``x,y,w,h`` (source pixels) into a positive rectangle."""
    if not value:
        return None
    parts = [part.strip() for part in value.replace("，", ",").split(",")]
    if len(parts) != 4:
        return None
    try:
        x, y, width, height = (int(float(part)) for part in parts)
    except ValueError:
        return None
    if width <= 0 or height <= 0:
        return None
    return x, y, width, height


def _inside_definition(element: ET.Element, parents: dict) -> bool:
    """Return True when the element sits inside a def/clip/mask/marker subtree."""
    node = parents.get(element)
    while node is not None:
        if local_name(node.tag) in DEFINITION_TAGS:
            return True
        node = parents.get(node)
    return False


def resolved_paint(element: ET.Element, parents: dict, rules: dict) -> tuple[tuple[int, int, int] | None, bool]:
    """Return ``(solid color, painted)`` for one element, converter-faithfully.

    颜色与「是否绘制」都按转换器的口径解析：属性 / `style=""` / `<style>` 类与标签规则 /
    父级继承；`fill` 与 `stroke` 都没写时，会被填充的标签按 SVG 默认**黑色**处理
    （`build_fill_xml` 就是 `fill or '#000000'`）。渐变等非纯色填充返回 `(None, True)`。
    """
    fill = inherited_value(element, parents, rules, "fill")
    stroke = inherited_value(element, parents, rules, "stroke")
    painted = is_paint(fill) or is_paint(stroke) or (fill is None and local_name(element.tag) in DEFAULT_FILL_TAGS)
    return first_color((fill, stroke)), painted


def _match_ratio(pixels, box: tuple[int, int, int, int], target: tuple[int, int, int]) -> float:
    """Fraction of pixels in ``box`` within ``COLOR_TOLERANCE`` of ``target``."""
    x0, y0, x1, y1 = box
    total = hit = 0
    for y in range(y0, y1):
        for x in range(x0, x1):
            pixel = pixels[x, y]
            total += 1
            if max(abs(pixel[channel] - target[channel]) for channel in range(3)) <= COLOR_TOLERANCE:
                hit += 1
    return hit / total if total else 0.0


def _ring_baseline(pixels, box: tuple[int, int, int, int], target: tuple[int, int, int], thickness: int) -> float:
    """Match ratio of the band just outside ``box`` (the local baseline)."""
    x0, y0, x1, y1 = box
    outer = (max(0, x0 - thickness), max(0, y0 - thickness), x1 + thickness, y1 + thickness)
    outer_ratio = _match_ratio(pixels, outer, target)
    inner_ratio = _match_ratio(pixels, box, target)
    outer_area = (outer[2] - outer[0]) * (outer[3] - outer[1])
    inner_area = (x1 - x0) * (y1 - y0)
    band_area = max(1, outer_area - inner_area)
    return max(0.0, (outer_ratio * outer_area - inner_ratio * inner_area) / band_area)


def _ring_thickness(box: tuple[int, int, int, int]) -> int:
    """Pick a ring band width proportional to the box, clamped to a sane range."""
    x0, y0, x1, y1 = box
    return max(4, min(24, (min(x1 - x0, y1 - y0) + 3) // 4))


def _covered_by_erase(box: tuple[int, int, int, int], erased: list[dict], padding: int) -> bool:
    """Return True when ``box`` sits inside one erased region (padding included)."""
    x0, y0, x1, y1 = box
    for region in erased:
        try:
            rx = int(region["x"]) - padding
            ry = int(region["y"]) - padding
            rw = int(region["width"]) + 2 * padding
            rh = int(region["height"]) + 2 * padding
        except (KeyError, TypeError, ValueError):
            continue
        covers_block = (
            rx - BBOX_TOLERANCE <= x0
            and ry - BBOX_TOLERANCE <= y0
            and rx + rw + BBOX_TOLERANCE >= x1
            and ry + rh + BBOX_TOLERANCE >= y1
        )
        if covers_block:
            return True
    return False


def _background_image(root: ET.Element) -> ET.Element | None:
    """Return the declared background-layer ``<image>``, if any."""
    for element in root.iter():
        if local_name(element.tag) != "image":
            continue
        if (element.get(BACKGROUND_ROLE_ATTR) or "").strip() == BACKGROUND_ROLE:
            return element
    return None


def baked_content_findings(module, svg_path: Path, registry_path: Path | None, skip_registry: bool) -> list:
    """Return repo-local findings for baked content colliding with the page's vectors."""

    def make(level: str, code: str, message: str, element: str | None = None):
        return module.Finding(level, code, message, element)

    try:
        root = ET.parse(svg_path).getroot()
    except (ET.ParseError, OSError) as exc:
        return [make("ERROR", "invalid-xml", str(exc))]

    background = _background_image(root)
    if background is None:
        return []
    if skip_registry:
        return [make("INFO", "baked-content-check-skipped", "跳过底图碰撞检查：--skip-asset-registry")]

    href = background.get("href") or background.get("{http://www.w3.org/1999/xlink}href")
    if not href or href.startswith(("http://", "https://", "//", "data:")):
        return []
    asset_path = (svg_path.parent / href).resolve()
    asset_id = Path(href).stem

    try:
        from PIL import Image  # noqa: PLC0415
    except ImportError:
        return [make(
            "INFO",
            "baked-content-check-skipped",
            "跳过底图碰撞检查：缺 Pillow（用 image2pptx/svg2pptx/.venv 的解释器运行即可启用）",
        )]
    if not asset_path.is_file():
        return [make("INFO", "baked-content-check-skipped", f"跳过底图碰撞检查：{href} 不存在", href)]

    registry = {}
    if registry_path is None:
        registry_path = svg_path.parent / REGISTRY_NAME
    try:
        registry = registry_entries(registry_path) or {}
    except (ValueError, OSError):
        registry = {}
    # 按**解析后的路径**查登记条目：href 写成 `./source_assets/images/x.png` 或换一种
    # 相对写法时也必须命中，否则 erasedRegions 会丢，抹干净的块会被误报成碰撞。
    entry: dict = {}
    for relative, candidate in registry.items():
        if (registry_path.parent / relative).resolve() == asset_path:
            entry = candidate if isinstance(candidate, dict) else {}
            break
    provenance = entry.get("provenance") if isinstance(entry, dict) else None
    erased = provenance.get("erasedRegions") if isinstance(provenance, dict) else []
    erased = erased if isinstance(erased, list) else []
    padding = int(provenance.get("erasePadding") or 0) if isinstance(provenance, dict) else 0

    with Image.open(asset_path) as asset_image:
        asset = asset_image.convert("RGB")
    asset_width, asset_height = asset.size
    pixels = asset.load()
    canvas_width, canvas_height = canvas_size(root)
    parents = {child: parent for parent in root.iter() for child in parent}
    rules = style_rules(root)

    findings: list = []
    checked = collisions = 0
    unmeasurable: list[str] = []
    for index, element in enumerate(root.iter()):
        tag = local_name(element.tag)
        if tag in NON_PAINT_TAGS or tag not in PAINT_TAGS:
            continue
        if _inside_definition(element, parents):
            continue
        color, painted = resolved_paint(element, parents, rules)
        if not painted:
            # 明确不绘制（fill/stroke 都是 none）的元素不需要占位矩形。
            continue
        label = f"{tag}#{element.get('id')}" if element.get("id") else f"{tag}[{index}]"
        declared = element.get(SOURCE_BBOX_ATTR)
        if declared is None:
            findings.append(make(
                "ERROR",
                "missing-source-bbox",
                f'背景层页面上每个绘制元素都要声明 {SOURCE_BBOX_ATTR}="x,y,w,h"（源图像素坐标，'
                "即测量出的该元素在源图里的占位矩形）；没有它无法判断底图是否已经烘死了同一处内容。"
                "颜色按属性 / style / <style> 类规则 / 父级继承解析（都没写时按 SVG 默认黑色填充），"
                "确实不绘制的元素请显式写 fill=\"none\" stroke=\"none\"",
                label,
            ))
            continue
        box = parse_bbox(declared)
        if box is None:
            findings.append(make(
                "ERROR",
                "source-bbox-invalid",
                f'{SOURCE_BBOX_ATTR}="{declared}" 不是 x,y,w,h（需四个数、宽高为正）',
                label,
            ))
            continue
        x, y, width, height = box
        outside_canvas = (
            x < -BBOX_TOLERANCE
            or y < -BBOX_TOLERANCE
            or x + width > asset_width + BBOX_TOLERANCE
            or y + height > asset_height + BBOX_TOLERANCE
        )
        if outside_canvas:
            findings.append(make(
                "ERROR",
                "source-bbox-out-of-canvas",
                f"占位矩形 {x},{y},{width},{height} 超出背景层资产 {asset_width}x{asset_height}；"
                f"（本页画布 {canvas_width:g}x{canvas_height:g}，坐标必须是**源图像素**）",
                label,
            ))
            continue
        if color is None:
            # 渐变 / pattern / currentColor：无法按纯色比对像素，如实报「这一处没测」。
            unmeasurable.append(label)
            continue

        checked += 1
        box_clamped = (max(0, x), max(0, y), min(asset_width, x + width), min(asset_height, y + height))
        inside = _match_ratio(pixels, box_clamped, color)
        baseline = _ring_baseline(pixels, box_clamped, color, _ring_thickness(box_clamped))
        if inside >= COLLISION_MIN_INSIDE and inside - baseline >= COLLISION_MIN_DELTA:
            collisions += 1
            hex_color = "#%02X%02X%02X" % color
            if _covered_by_erase(box, erased, padding):
                findings.append(make(
                    "ERROR",
                    "erase-incomplete",
                    f"底图 {box} 处仍有与元素同色（{hex_color}）的内容（占比 {inside:.0%}，四周基线 {baseline:.0%}）："
                    "该区域登记进了 provenance.erasedRegions 但没有被抹干净。重新抽背景层并确认 --erase-region 覆盖整块内容",
                    label,
                ))
            else:
                findings.append(make(
                    "ERROR",
                    "baked-content-collision",
                    f"底图在 {box} 处已经含有与元素同色（{hex_color}）的内容（占比 {inside:.0%}，四周基线 {baseline:.0%}）："
                    "源图是成品页截图，这一处内容已经烘死在像素里。垫底 + 重画会让它出现两遍，"
                    "而且用户改字时旧字仍在。用 `crop_source_asset.py --kind background-layer --erase-region "
                    f"{x},{y},{width},{height}` 把它从底图抹掉后重抽（同源同区域的背景层会替换同一资产 "
                    f"{asset_id}，SVG 的 href 不用改），或改走整页快照（--allow-full-canvas-image）",
                    label,
                ))
        elif _covered_by_erase(box, erased, padding):
            findings.append(make(
                "INFO",
                "erase-unnecessary",
                f"底图 {box} 处本来没有与元素同色的内容，抹除这一块没有必要性（会轻微损伤照片纹理）",
                label,
            ))

    if unmeasurable:
        findings.append(make(
            "INFO",
            "baked-content-unmeasurable",
            f"以下绘制元素用渐变/pattern/currentColor 填充，无法按纯色做底图像素比对，"
            f"本页对它们只核对了 {SOURCE_BBOX_ATTR}、**没有测底图碰撞**：{', '.join(unmeasurable)}。"
            "这一处若在底图里也是烘死的图，交付前必须人工看一眼（或改用纯色/抹掉底图该块）",
        ))

    findings.append(make(
        "INFO",
        "baked-content-policy-repo",
        f"底图碰撞策略：背景层页面按 {SOURCE_BBOX_ATTR} 逐元素比对底图像素"
        f"（同色占比 ≥{COLLISION_MIN_INSIDE:.0%} 且高出四周基线 ≥{COLLISION_MIN_DELTA:.0%} 即碰撞）；"
        f"checked {checked} element(s), collisions {collisions}, unmeasurable {len(unmeasurable)}",
    ))
    return findings
