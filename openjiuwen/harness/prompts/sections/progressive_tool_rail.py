# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Prompt sections for ProgressiveToolRail."""

from __future__ import annotations

from typing import Dict, Iterable, List, Optional

from openjiuwen.harness.prompts.builder import PromptSection
from openjiuwen.harness.prompts.sections import SectionName

_MAX_DEFERRED_TOOL_SUMMARY_CHARS = 120


PROGRESSIVE_TOOL_NAVIGATION_HEADER: Dict[str, str] = {
    "cn": (
        "## 工具导航\n"
        "下面的内容用于说明当前 session 中的工具。延迟工具需要先通过 `tool_search` 找到；"
        "搜索结果会包含完整参数 schema，下一轮可以直接调用。\n"
    ),
    "en": (
        "## Tool Navigation\n"
        "The entries below describe tools available in the current session. Deferred "
        "tools become callable after `tool_search` returns them, with their complete "
        "parameter schemas.\n"
    ),
}

PROGRESSIVE_TOOL_NAVIGATION_EMPTY: Dict[str, str] = {
    "cn": "- （当前没有可展示的导航条目）",
    "en": "- (no navigation entries available)",
}


PROGRESSIVE_TOOL_RULES: Dict[str, str] = {
    "cn": (
        "# 工具选路与发现\n"
        "需要工具时，优先使用本次已暴露且适合任务的直接工具。文件查找、读写或编辑优先用专用工具；"
        "缺合适的直接工具时用 tool_search 按意图发现，再用 tool_call 执行延迟工具。"
        "按版本应用当前会话的目录更新；旧消息、旧搜索结果或子 Agent 提到的名称不能证明工具现在可用。"
        "不要通过 Bash、其他工具或委派绕过工具可用性及审批。"
    ),
    "en": (
        "# Tool Selection and Discovery\n"
        "Use a suitable exposed direct tool first. "
        "Use `read_file`, `glob`, and `grep` for file operations they cover. "
        "Issue independent reads and searches in the same response. "
        "Reserve Bash for operations that require a shell. "
        "When no direct tool fits, use tool_search to discover by intent and tool_call to execute a deferred tool. "
        "Apply the current session's catalog updates in version order. "
        "Old messages, search results or subagent references cannot establish current tool availability. "
        "Do not bypass availability or approval via Bash, other tools or delegation."
    ),
}


def build_navigation_prompt(
    entries: Iterable[str],
    language: str = "cn",
) -> str:
    lang = language if language in PROGRESSIVE_TOOL_NAVIGATION_HEADER else "cn"
    items: List[str] = [item for item in entries if item]
    header = PROGRESSIVE_TOOL_NAVIGATION_HEADER[lang]
    if not items:
        return header + "\n" + PROGRESSIVE_TOOL_NAVIGATION_EMPTY[lang]
    return header + "\n" + "\n".join(items)


def build_navigation_section(
    entries: Iterable[str],
    language: str = "cn",
) -> "PromptSection":
    return PromptSection(
        name=SectionName.TOOL_NAVIGATION,
        content={language: build_navigation_prompt(entries, language)},
        priority=72,
        category="system_prompt",
    )


def _render_deferred_tool_descriptions(
    tool_descriptions: Optional[Dict[str, str]],
    language: str,
) -> str:
    """Render the runtime deferred-tool summary for the prompt section."""
    if not tool_descriptions:
        return (
            "（当前没有可通过 tool_search 搜索的 deferred 工具。）"
            if language == "cn"
            else "(No deferred tools are currently available through tool_search.)"
        )

    rendered: list[str] = []
    for name, description in sorted(tool_descriptions.items()):
        compact_description = _compact_tool_description(description)
        rendered.append(
            f"- **{name}**: {compact_description}"
            if compact_description
            else f"- **{name}**"
        )
    return "\n".join(rendered)


def _compact_tool_description(description: str) -> str:
    """Keep only a short capability summary in the system prompt."""
    compact = " ".join(str(description or "").split())
    if len(compact) <= _MAX_DEFERRED_TOOL_SUMMARY_CHARS:
        return compact

    sentence_endings = ("。", ".", "！", "!", "？", "?")
    first_ending = -1
    for index, char in enumerate(compact):
        if index == 0 or char not in sentence_endings:
            continue
        if char in "。！？" or index + 1 == len(compact) or compact[index + 1] == " ":
            first_ending = index
            break
    if 0 < first_ending < _MAX_DEFERRED_TOOL_SUMMARY_CHARS:
        return compact[: first_ending + 1]

    return compact[: _MAX_DEFERRED_TOOL_SUMMARY_CHARS - 1].rstrip() + "…"


def build_progressive_tool_rules_prompt(
    language: str = "cn",
    deferred_tool_descriptions: Optional[Dict[str, str]] = None,
    *,
    include_catalog: bool = True,
) -> str:
    """Build the stable rules and this session's initial deferred-tool catalog.

    The descriptions are captured once for the session.  Later catalog changes
    are rendered separately by ``ProgressiveToolRail`` as system attachments,
    so the stable prompt prefix is not rewritten.
    """

    lang = language if language in PROGRESSIVE_TOOL_RULES else "cn"
    prompt = PROGRESSIVE_TOOL_RULES[lang]
    if not include_catalog:
        return prompt
    prompt += "\n\n"
    if lang == "cn":
        prompt += (
            "## 当前可通过 tool_search 搜索的 deferred 工具（session 初始目录）\n\n"
            f"{_render_deferred_tool_descriptions(deferred_tool_descriptions, lang)}"
        )
    else:
        prompt += (
            "## Deferred tools available through tool_search (initial session directory)\n\n"
            f"{_render_deferred_tool_descriptions(deferred_tool_descriptions, lang)}"
        )
    return prompt


def render_deferred_tool_catalog_snapshot(
    tool_descriptions: Optional[Dict[str, str]],
    *,
    language: str = "cn",
    version: int = 1,
) -> str:
    """Render a complete deferred-tool directory attachment."""

    lang = language if language in PROGRESSIVE_TOOL_RULES else "cn"
    description_text = _render_deferred_tool_descriptions(tool_descriptions, lang)
    if lang == "cn":
        return (
            "## 当前可通过 tool_search 搜索的 deferred 工具\n\n"
            f"目录版本：{version}\n\n"
            f"{description_text}"
        )
    return (
        "## Deferred tools available through tool_search\n\n"
        f"Catalog version: {version}\n\n"
        f"{description_text}"
    )


def render_deferred_tool_catalog_delta(
    added: Optional[Dict[str, str]],
    updated: Optional[Dict[str, str]],
    removed: Optional[list[str]],
    *,
    language: str = "cn",
    version: int = 1,
) -> str:
    """Render an incremental deferred-tool directory update attachment."""

    lang = language if language in PROGRESSIVE_TOOL_RULES else "cn"
    added = added or {}
    updated = updated or {}
    removed = sorted(removed or [])

    if lang == "cn":
        sections: list[str] = []
        if added:
            sections.append(
                "### 新增（可通过 tool_search 搜索）\n\n"
                f"{_render_deferred_tool_descriptions(added, lang)}"
            )
        if updated:
            sections.append(
                "### 修改（旧结果失效，需重新搜索）\n\n"
                f"{_render_deferred_tool_descriptions(updated, lang)}"
            )
        if removed:
            sections.append(
                "### 删除（当前不可用）\n\n"
                + "\n".join(f"- **{name}**" for name in removed)
            )
        body = "\n\n".join(sections) if sections else "本次没有变化。"
        return (
            "## deferred 工具目录更新（立即生效）\n\n"
            f"目录版本：{version}\n\n"
            "仅列出本次变化；未列出的工具保持不变。本更新覆盖旧目录和历史搜索结果。\n\n"
            f"{body}"
        )

    sections = []
    if added:
        sections.append(
            "### Added (searchable through tool_search)\n\n"
            f"{_render_deferred_tool_descriptions(added, lang)}"
        )
    if updated:
        sections.append(
            "### Updated (old results invalid; search again)\n\n"
            f"{_render_deferred_tool_descriptions(updated, lang)}"
        )
    if removed:
        sections.append(
            "### Removed (unavailable now)\n\n"
            + "\n".join(f"- **{name}**" for name in removed)
        )
    body = "\n\n".join(sections) if sections else "No changes."
    return (
        "## Deferred-tool directory update (effective immediately)\n\n"
        f"Catalog version: {version}\n\n"
        "Only changed tools are listed; omitted tools are unchanged. This update supersedes the "
        "old directory and historical search results.\n\n"
        f"{body}"
    )


def build_progressive_tool_rules_section(
    language: str = "cn",
    deferred_tool_descriptions: Optional[Dict[str, str]] = None,
) -> "PromptSection":
    return PromptSection(
        name=SectionName.PROGRESSIVE_TOOL_RULES,
        content={
            language: build_progressive_tool_rules_prompt(
                language,
                deferred_tool_descriptions,
            )
        },
        priority=75,
        category="system_prompt",
    )


def build_navigation_entry(
    *,
    name: str,
    group: str,
    status: str,
    summary: str,
    language: str = "cn",
) -> str:
    if language == "en":
        return f"- {name} [{group}, {status}]: {summary}"
    return f"- {name} [{group}, {status}]：{summary}"


def build_multilingual_navigation_section(
    entries_cn: Iterable[str],
    entries_en: Iterable[str],
) -> "PromptSection":
    return PromptSection(
        name=SectionName.TOOL_NAVIGATION,
        content={
            "cn": build_navigation_prompt(entries_cn, "cn"),
            "en": build_navigation_prompt(entries_en, "en"),
        },
        priority=72,
        category="system_prompt",
    )


def build_multilingual_progressive_tool_rules_section(
    deferred_tool_descriptions: Optional[Dict[str, str]] = None,
    *,
    include_catalog: bool = True,
) -> "PromptSection":
    return PromptSection(
        name=SectionName.PROGRESSIVE_TOOL_RULES,
        content={
            "cn": build_progressive_tool_rules_prompt(
                "cn",
                deferred_tool_descriptions,
                include_catalog=include_catalog,
            ),
            "en": build_progressive_tool_rules_prompt(
                "en",
                deferred_tool_descriptions,
                include_catalog=include_catalog,
            ),
        },
        priority=75,
        category="tools",
    )
