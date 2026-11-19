#!/usr/bin/env python3
"""遮罩层（渐变叠层）策略 for the image2pptx route.

仓内新增模块（见 ../SKILL.md）。源图底色是照片时，压在上面的**遮罩层**通常是一层
半透明渐变。这一层必须用**矢量**表达，不能裁成栅格：`<image>` 的 `opacity` 在
svg2pptx 里被静默丢弃（实测 `opacity` / `style="opacity:…"` 都不产生 `<a:alphaModFix>`），
而 `<rect fill="url(#g)">` 会转成原生 `<a:gradFill>`，`stop-opacity` 逐档落成
`<a:alpha>`——可编辑、可改色。

上游 `image-to-editable-svg` 是逐字节副本，禁止改动，所以它的两个口子在这里接管：

1. 上游把 `linearGradient` / `radialGradient` / `stop` 判 `unsupported-element` WARNING。
   转换器**实际支持**（`svg2pptx/vendor/.../drawingml_styles.py: build_gradient_fill`
   → `<a:gradFill>`），所以本路由撤回该 WARNING；否则 `--strict` 永远失败。
2. 上游只校验 `marker-*` 引用，不校验 `fill` / `stroke` 的 `url(#id)`。悬空引用会
   让图形**静默变成 `<a:noFill/>`（形状消失）**且退出码仍为 0，所以本路由补上断言。
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

from svg_common import LENGTH, local_name, presentation_value, tag_name_of_label

# 上游会误报 unsupported-element 的转换器已支持标签。
GRADIENT_TAGS = frozenset({"linearGradient", "radialGradient", "stop"})
GRADIENT_DEF_TAGS = frozenset({"linearGradient", "radialGradient"})
PAINT_ATTRS = ("fill", "stroke")
# `<a:gradFill>` 至少要两档色标才有意义；单档等价于纯色，说明作者漏了 stop。
MIN_STOPS = 2
XLINK_HREF = "{http://www.w3.org/1999/xlink}href"


def filter_convertible_findings(findings: list) -> tuple[list, int]:
    """Drop upstream ``unsupported-element`` warnings for converter-supported gradient tags.

    Returns the kept findings and how many were withdrawn.
    """
    kept: list = []
    withdrawn = 0
    for item in findings:
        if item.code == "unsupported-element" and tag_name_of_label(item.element) in GRADIENT_TAGS:
            withdrawn += 1
            continue
        kept.append(item)
    return kept, withdrawn


def _stops(gradient: ET.Element) -> list[ET.Element]:
    """Return the direct ``<stop>`` children of one gradient definition."""
    return [child for child in gradient if local_name(child.tag) == "stop"]


def _paint_reference(element: ET.Element, attr: str) -> str | None:
    """Return the gradient/paint id referenced by ``fill``/``stroke``, if any."""
    value = presentation_value(element, attr)
    if not value:
        return None
    text = value.strip()
    if not text.startswith("url("):
        return None
    inner = text[text.find("(") + 1:text.rfind(")")].strip().strip("'\"")
    return inner[1:] if inner.startswith("#") else None


def gradient_findings(module, svg_path: Path) -> list:
    """Return repo-local findings for gradient definitions and paint references."""

    def make(level: str, code: str, message: str, element: str | None = None):
        return module.Finding(level, code, message, element)

    try:
        root = ET.parse(svg_path).getroot()
    except (ET.ParseError, OSError) as exc:
        return [make("ERROR", "invalid-xml", str(exc))]

    elements = list(root.iter())
    identifiers = {element.get("id") for element in elements if element.get("id")}
    gradients = {
        element.get("id"): element
        for element in elements
        if local_name(element.tag) in GRADIENT_DEF_TAGS and element.get("id")
    }

    findings: list = []
    for gradient_id, gradient in gradients.items():
        label = f"{local_name(gradient.tag)}#{gradient_id}"
        if gradient.get("href") or gradient.get(XLINK_HREF):
            findings.append(make(
                "ERROR",
                "gradient-inheritance-unsupported",
                "渐变不支持 xlink:href 继承（转换器只读本元素的 <stop>）；把 stop 直接写在本元素里",
                label,
            ))
        stops = _stops(gradient)
        if len(stops) < MIN_STOPS:
            findings.append(make(
                "ERROR",
                "gradient-too-few-stops",
                f"渐变只有 {len(stops)} 档色标，至少需要 {MIN_STOPS} 档；"
                "单档等价于纯色，遮罩层会与预期不符",
                label,
            ))
        for index, stop in enumerate(stops):
            offset = stop.get("offset")
            if offset is None or not LENGTH.match(offset):
                findings.append(make(
                    "ERROR",
                    "gradient-stop-offset-invalid",
                    f"<stop> 的 offset 必须是 0-1 或百分比，实际 {offset!r}",
                    f"{label} stop[{index}]",
                ))
            if not (stop.get("stop-color") or presentation_value(stop, "stop-color")):
                findings.append(make(
                    "ERROR",
                    "gradient-stop-color-missing",
                    "<stop> 缺少 stop-color；转换器会退化成空填充",
                    f"{label} stop[{index}]",
                ))

    for index, element in enumerate(elements):
        tag = local_name(element.tag)
        for attr in PAINT_ATTRS:
            reference = _paint_reference(element, attr)
            if reference is None or reference in identifiers:
                continue
            findings.append(make(
                "ERROR",
                "unresolved-paint-reference",
                f'{attr}="url(#{reference})" 指向不存在的定义；转换器会静默写成 <a:noFill/>，'
                "图形消失而退出码仍为 0",
                f"{tag}#{element.get('id')}" if element.get("id") else f"{tag}[{index}]",
            ))

    findings.append(make(
        "INFO",
        "gradient-policy-repo",
        "遮罩层策略：linearGradient/radialGradient 转原生 <a:gradFill>（stop-opacity → <a:alpha>）；"
        f"checked {len(gradients)} gradient(s)",
    ))
    return findings
