#!/usr/bin/env python3
"""字体可移植性策略 for the image2pptx route.

仓内新增模块（见 ../SKILL.md）。图片转 PPT 的产物要跨平台打开：制作/复核在 macOS 上跑，
但用户多半在 Windows/Office 或 WPS 里打开。`<text>` 只写一个具体字体族时，**目标机缺这个
字体就会静默回退**，字宽与基线随之漂移——轻则与背景层里烘死的内容错位，重则溢出卡片。

一次真实事故（会话 `20261023153651`）：SVG 里 4 条文字全是 `font-family="Microsoft YaHei"`
单值，而本机（macOS）实测 0 匹配；路由要求「字体使用已确认安装的 CJK 字体」，却没有任何检查。
交付总结甚至自己写了「跨平台可能出现字体替代导致的细微度量差异」——发现了风险也没处理。

上游 `validate_pptx_svg.py` 只检查 `font-family` **是否存在**（`implicit-text-font-family`
WARNING），不检查它有没有兜底。本模块补上这一条：**要么给一条跨平台兜底链，要么用通用族**。

判定为 WARNING 而不是 ERROR：它不影响本机渲染，是非确定性风险；路由以 `--strict` 跑预检，
WARNING 即失败，所以仍然会拦住交付。
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

from svg_common import local_name, presentation_value

# 通用字体族：任何平台都能解析，单值也放行。
GENERIC_FAMILIES = frozenset(
    {"serif", "sans-serif", "monospace", "cursive", "fantasy", "system-ui", "ui-sans-serif", "ui-serif"}
)
# 推荐的 CJK 兜底链（Windows → macOS → Linux，最后落到通用族）。
RECOMMENDED_CHAIN = "Microsoft YaHei, PingFang SC, Hiragino Sans GB, Noto Sans CJK SC, sans-serif"
MIN_FAMILIES = 2


def font_families(value: str | None) -> list[str]:
    """Split a CSS ``font-family`` value into its family names (quotes stripped)."""
    if not value:
        return []
    families: list[str] = []
    for part in value.split(","):
        name = part.strip().strip("'\"").strip()
        if name:
            families.append(name)
    return families


def font_findings(module, svg_path: Path) -> list:
    """Return repo-local findings for ``font-family`` portability on every ``<text>``."""

    def make(level: str, code: str, message: str, element: str | None = None):
        return module.Finding(level, code, message, element)

    try:
        root = ET.parse(svg_path).getroot()
    except (ET.ParseError, OSError) as exc:
        return [make("ERROR", "invalid-xml", str(exc))]

    findings: list = []
    checked = 0
    for index, element in enumerate(root.iter()):
        if local_name(element.tag) != "text":
            continue
        declared = presentation_value(element, "font-family")
        if not declared:
            # 缺 font-family 由上游 implicit-text-font-family 负责，这里不重复报。
            continue
        checked += 1
        families = font_families(declared)
        label = f"text#{element.get('id')}" if element.get("id") else f"text[{index}]"
        if len(families) >= MIN_FAMILIES:
            continue
        if families and families[0].lower() in GENERIC_FAMILIES:
            continue
        findings.append(make(
            "WARNING",
            "font-family-needs-fallback",
            f'font-family="{declared}" 只有一个具体字体族，目标机缺它就会静默回退、字宽与基线漂移'
            f"（本机是否安装该字体与用户机器无关）。改成跨平台兜底链，例如：{RECOMMENDED_CHAIN}",
            label,
        ))

    findings.append(make(
        "INFO",
        "font-policy-repo",
        f"字体策略：每个 <text> 的 font-family 至少 {MIN_FAMILIES} 个族或一个通用族"
        f"（checked {checked} text element(s)）",
    ))
    return findings
