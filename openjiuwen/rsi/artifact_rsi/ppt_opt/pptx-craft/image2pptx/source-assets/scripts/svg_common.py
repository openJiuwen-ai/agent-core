#!/usr/bin/env python3
"""SVG parsing helpers shared by the image2pptx route policies.

仓内新增模块（见 ../SKILL.md）。`svg_canvas.py`（批次画布）、`svg_gradient.py`
（遮罩层/渐变）与 `preflight_svg.py`（栅格与背景层）共用这批无状态的小工具：
标签名归一化、长度/百分比解析、finding 标签反解标签名，以及**属性取值**。

属性取值有三层，取哪一层由调用方决定：

- `presentation_value()`：只看元素自身的属性与 `style=""`（够用但不看 CSS）；
- `style_rules()` / `css_value()`：额外解析 `<style>` 里的简单类/标签规则，级联顺序
  与转换器 `svg_to_editable_pptx.stage_svg` 内联 CSS 的口径一致（标签规则 < 类规则 <
  `style=""` > 表现属性）；
- `inherited_value()`：在上一层的基线上再向父级回溯，实现 SVG 的**继承**。

放在这里而不是 `asset_registry.py`：后者只承载资产登记表相关契约，把 SVG 解析塞
进去会让两个关注点互相污染。
"""

from __future__ import annotations

import re

# 允许 `12`、`12.5`、`50%`（带可选正负号与空白）的 SVG 长度。
LENGTH = re.compile(r"^\s*([-+]?(?:\d+(?:\.\d*)?|\.\d+))\s*(%?)\s*$")
# 从任意字符串里挑出全部数字（viewBox、WxH 等）。
NUMBER = re.compile(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)")
# finding 的 element 形如 `linearGradient#bg` / `stop[3]` / `image[0]`。
_LABEL_TAG = re.compile(r"^([A-Za-z][A-Za-z0-9]*)")
# CSS：注释、规则块、类选择器、整条选择器就是标签名。
_CSS_COMMENT = re.compile(r"/\*.*?\*/", re.S)
_CSS_RULE = re.compile(r"([^{}]+)\{([^{}]*)\}")
_CSS_CLASS = re.compile(r"\.([A-Za-z_][\w-]*)")
_CSS_TAG = re.compile(r"[A-Za-z_][\w-]*")
# 明确「不绘制」的取值；其余取值（含 url(...)、currentColor）都算有形绘制。
NON_PAINT_VALUES = frozenset({"none", "transparent", "currentcolor"})


def local_name(tag: str) -> str:
    """Return an XML tag name without its namespace."""
    return tag.rsplit("}", 1)[-1]


def tag_name_of_label(label: str | None) -> str:
    """Return the tag name encoded in a finding's element label (``stop[3]`` -> ``stop``)."""
    if not label:
        return ""
    match = _LABEL_TAG.match(label.strip())
    return match.group(1) if match else ""


def length(value: str | None, extent: float) -> float | None:
    """Parse an SVG length, resolving percentages against one canvas extent."""
    if not value:
        return None
    match = LENGTH.match(value)
    if not match:
        return None
    number = float(match.group(1))
    return extent * number / 100.0 if match.group(2) == "%" else number


def declarations(block: str) -> dict[str, str]:
    """Parse a CSS declaration block (``fill: #fff; stroke: none``) into a property map."""
    result: dict[str, str] = {}
    for item in block.split(";"):
        if ":" not in item:
            continue
        key, value = item.split(":", 1)
        key, value = key.strip(), value.strip()
        if key and value:
            result[key] = value.strip("'\"")
    return result


def style_rules(root) -> dict[str, dict[str, str]]:
    """Collect simple class/element rules from ``<style>`` blocks.

    与转换器 `svg_to_editable_pptx.collect_class_rules` 同一子集：只认简单选择器里的类名
    （复合选择器 `rect.card` 也只取类名）与「整条选择器就是一个标签名」的规则（键为
    ``@tag:<tag>``）。不做后代/伪类/优先级——转换器也不做，超出这个子集的写法在转换时
    同样不生效，所以按同一口径判定才是忠实的。
    """
    rules: dict[str, dict[str, str]] = {}
    for element in root.iter():
        if local_name(element.tag) != "style":
            continue
        css = _CSS_COMMENT.sub("", "".join(element.itertext()))
        for selectors, body in _CSS_RULE.findall(css):
            parsed = declarations(body)
            if not parsed:
                continue
            for selector in selectors.split(","):
                selector = selector.strip()
                for class_name in _CSS_CLASS.findall(selector):
                    rules.setdefault(class_name, {}).update(parsed)
                if _CSS_TAG.fullmatch(selector):
                    rules.setdefault(f"@tag:{selector}", {}).update(parsed)
    return rules


def presentation_value(element, name: str) -> str | None:
    """Return a presentation attribute, falling back to the same property in ``style``.

    SVG 里同一个属性既能写成 XML 属性（``fill="url(#g)"``），也能写进 ``style``
    （``style="fill:url(#g)"``）。两处都要看，否则会漏判。

    注意：本函数**不解析 `<style>` 规则、不向父级继承**。判定「绘制元素到底什么颜色」时
    请用 `inherited_value()`，否则经类选择器或 `<g fill=...>` 上色的元素会被静默跳过。
    """
    value = element.get(name)
    if value is not None:
        return value
    style = element.get("style", "")
    match = re.search(rf"(?:^|;)\s*{re.escape(name)}\s*:\s*([^;]+)", style)
    return match.group(1).strip() if match else None


def css_value(element, rules: dict[str, dict[str, str]], name: str) -> str | None:
    """Resolve one property on one element, CSS rules included but no inheritance.

    级联顺序与转换器内联 CSS 时一致：标签规则 → 类规则（按 `class` 里的顺序覆盖）→
    `style=""`；以上都没写才回落到表现属性（CSS 规则优先于表现属性，与 SVG 规范一致）。
    """
    cascaded: dict[str, str] = dict(rules.get(f"@tag:{local_name(element.tag)}", {}))
    for class_name in (element.get("class") or "").split():
        cascaded.update(rules.get(class_name, {}))
    cascaded.update(declarations(element.get("style", "")))
    if name in cascaded:
        return cascaded[name]
    return element.get(name)


def inherited_value(element, parents: dict, rules: dict[str, dict[str, str]], name: str) -> str | None:
    """Resolve one property with SVG inheritance (element first, then nearest ancestor)."""
    node = element
    seen: set[int] = set()
    while node is not None and id(node) not in seen:
        seen.add(id(node))
        value = css_value(node, rules, name)
        if value is not None:
            return value
        node = parents.get(node)
    return None


def parse_color(value: str | None) -> tuple[int, int, int] | None:
    """Parse an ``#rgb``/``#rrggbb`` solid color; ``None`` for non-solid or unstyled paints."""
    if not value:
        return None
    text = value.strip()
    if not text.startswith("#") or text.lower() in NON_PAINT_VALUES:
        return None
    digits = text[1:]
    if len(digits) == 3:
        digits = "".join(character * 2 for character in digits)
    if len(digits) != 6:
        return None
    try:
        return tuple(int(digits[index:index + 2], 16) for index in (0, 2, 4))
    except ValueError:
        return None


def first_color(values) -> tuple[int, int, int] | None:
    """Return the first value that parses as a solid color (fill first, then stroke)."""
    for value in values:
        color = parse_color(value)
        if color is not None:
            return color
    return None


def is_paint(value: str | None) -> bool:
    """Return True when a resolved paint value actually draws something on the canvas."""
    return bool(value) and value.strip().lower() not in NON_PAINT_VALUES


def solid_color(element) -> tuple[int, int, int] | None:
    """Return the element's own solid fill (or stroke) as RGB.

    只读元素自身的属性与 `style=""`（`presentation_value`），不含 CSS 规则与继承；
    需要完整口径时用 `svg_baked_content.resolved_paint()`。
    """
    return first_color([presentation_value(element, "fill"), presentation_value(element, "stroke")])
