#!/usr/bin/env python3
"""背景层策略 for the image2pptx route.

仓内新增模块（见 ../SKILL.md）。源图**底色本身是一张照片/渐变图**时，历史上只有两条
极端路：把整张源图垫底（`full-canvas-image` 一律拒绝）或者完全放弃底色、用几十条纯色
矩形近似（实测 30 条横带把源图的左右向渐变整个抹掉，交付图与源图 MAE 18.6/255）。

本模块给出中间那条合法路：**满幅栅格只作最底层，其余内容照旧矢量重建**。
放行条件全部是确定性的：

| 条件 | 反例 |
| --- | --- |
| `<image>` 声明 `data-pptx-role="background"` | 未声明的整图垫底 → 仍判 `full-canvas-image` |
| 登记 `provenance.kind == "background-layer"` | 用 `image-region` 冒充背景 → `background-layer-not-registered` |
| 满幅覆盖画布 | 不满幅会留下未覆盖的边条 → `background-layer-not-full-bleed` |
| 是页面第一个绘制元素（之前无 text/image） | 背景压住了已画内容 → `background-layer-not-bottom` |
| 之上至少有一个矢量元素 | 整页只有栅格＝快照，应走 `--allow-full-canvas-image` → `background-layer-without-content` |
| 一页最多一个 | 两个背景层互相遮盖 → `multiple-background-layers` |
"""

from __future__ import annotations

import xml.etree.ElementTree as ET

from svg_common import local_name

# 背景层的声明值：`<image data-pptx-role="background" …>`
BACKGROUND_ROLE = "background"
BACKGROUND_ROLE_ATTR = "data-pptx-role"
# 满幅判定容差（px）：等比贴合换算出的亚像素误差应当放行。
BLEED_TOLERANCE = 0.5
# 会在幻灯片上「画东西」的元素；非绘制元素（defs/title/desc/…）不参与压底判定。
VECTOR_PAINT_TAGS = frozenset(
    {"rect", "path", "circle", "ellipse", "polygon", "polyline", "line", "text"}
)
NON_PAINT_TAGS = frozenset({"defs", "title", "desc", "metadata", "style", "svg"})


def is_background_declared(element: ET.Element) -> bool:
    """Return True when an ``<image>`` declares itself as the page background layer."""
    return (element.get(BACKGROUND_ROLE_ATTR) or "").strip() == BACKGROUND_ROLE


def is_full_bleed(x: float, y: float, width: float, height: float, canvas) -> bool:
    """Return True when a rectangle covers the whole canvas (within tolerance)."""
    canvas_width, canvas_height = canvas
    if canvas_width <= 0 or canvas_height <= 0:
        return False
    return (
        x <= BLEED_TOLERANCE
        and y <= BLEED_TOLERANCE
        and x + width >= canvas_width - BLEED_TOLERANCE
        and y + height >= canvas_height - BLEED_TOLERANCE
    )


def paint_order(root: ET.Element, parents: dict) -> list[ET.Element]:
    """Return root's painting elements in document order (``<defs>`` subtrees excluded)."""
    order: list[ET.Element] = []
    for element in root.iter():
        if local_name(element.tag) in NON_PAINT_TAGS:
            continue
        ancestor = parents.get(element)
        inside_defs = False
        while ancestor is not None:
            if local_name(ancestor.tag) == "defs":
                inside_defs = True
                break
            ancestor = parents.get(ancestor)
        if not inside_defs:
            order.append(element)
    return order


def declared_background_findings(module, element, label, order, registry, skip_registry) -> list:
    """Run the extra gates that only apply to a declared background layer."""

    def make(level: str, code: str, message: str, elem: str | None = None):
        return module.Finding(level, code, message, elem)

    findings: list = []
    href = element.get("href") or element.get("{http://www.w3.org/1999/xlink}href")
    if not skip_registry and isinstance(registry, dict):
        entry = registry.get(str(href)) if href else None
        provenance = entry.get("provenance") if isinstance(entry, dict) else None
        kind = provenance.get("kind") if isinstance(provenance, dict) else None
        if kind != "background-layer":
            findings.append(make(
                "ERROR",
                "background-layer-not-registered",
                f'声明了 {BACKGROUND_ROLE_ATTR}="background"，但 {href} 的登记 '
                f'provenance.kind 不是 background-layer（实际 {kind or "未登记"}）；'
                "背景层必须用 crop_source_asset.py --kind background-layer 抽取并登记",
                label,
            ))

    try:
        position = next(index for index, item in enumerate(order) if item is element)
    except StopIteration:
        return findings

    blockers = sorted({
        local_name(item.tag)
        for item in order[:position]
        if local_name(item.tag) in ("text", "image")
    })
    if blockers:
        findings.append(make(
            "ERROR",
            "background-layer-not-bottom",
            f"背景层之前还有 {blockers}：背景层会盖住已画的内容；它必须是页面第一个绘制元素",
            label,
        ))

    if not any(local_name(item.tag) in VECTOR_PAINT_TAGS for item in order[position + 1:]):
        findings.append(make(
            "ERROR",
            "background-layer-without-content",
            "背景层之上没有任何矢量元素：这已经不是「背景层 + 可编辑内容」，而是整页快照。"
            "整页快照请走 --allow-full-canvas-image，并在交付报告里写明内部元素不可编辑",
            label,
        ))
    return findings
