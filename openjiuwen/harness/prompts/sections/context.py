# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Context prompt section for DeepAgent - reads stable workspace config files."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Iterable, Optional
import re
import threading

from openjiuwen.core.foundation.tool.base import ToolCard
from openjiuwen.core.sys_operation.base import OperationMode
from openjiuwen.harness.prompts.workspace_content.workspace_header import (
    CONTEXT_HEADER,
    CONTEXT_FILE_TITLES,
    CONTEXT_FILES,
)
from openjiuwen.harness.workspace.workspace import WorkspaceNode
from openjiuwen.harness.prompts.sections import SectionName

if TYPE_CHECKING:
    from openjiuwen.harness.prompts.builder import PromptSection

CONTEXT_SECTION_BY_FILE = {
    "AGENT.md": "context.agent",
    "SOUL.md": "context.soul",
    "HEARTBEAT.md": "context.heartbeat",
    "USER.md": "context.user",
    "IDENTITY.md": "context.identity",
}

_IDENTITY_FILLED_NAME_RE = re.compile(
    r"^\s*[-*]?\s*(?:\*\*)?(?:名字|Name)[：:](?:\*\*)?\s*(?P<name>\S.*?)\s*$",
    re.MULTILINE,
)


# ---------------------------------------------------------------------------
# Template detection
# ---------------------------------------------------------------------------

# Marker phrases found only in unfilled workspace templates.
_TEMPLATE_MARKERS = (
    "此处应保存的内容",
    "What should be saved here",
    "在你们的第一次对话中填写",
    "Fill this in during your first",
    "在这里添加你需要",
    "Add your periodic tasks here",
)


def _is_unfilled_template(content: str, max_template_len: int = 500) -> bool:
    """Return True if *content* looks like an unfilled workspace template.

    Rules (applied in order):
    1. Files longer than *max_template_len* are never considered templates.
    2. After stripping HTML comments, if nothing remains → template.
    3. If any ``_TEMPLATE_MARKERS`` phrase appears in the raw content → template.
    4. After also stripping Markdown headings, if nothing remains → template.
    """
    if len(content) > max_template_len:
        return False
    text = re.sub(r'<!--.*?-->', '', content, flags=re.DOTALL).strip()
    if not text:
        return True
    for marker in _TEMPLATE_MARKERS:
        if marker in content:
            return True
    no_headings = re.sub(r'^#{1,6}\s+.*$', '', text, flags=re.MULTILINE).strip()
    return not no_headings


def _clean_agent_name(raw_name: str) -> str:
    name = raw_name.strip()
    name = re.sub(r"\s*[（(].*?(权威|见\s*IDENTITY\.md).*?[）)]\s*$", "", name).strip()
    return name.strip("`\"'“”‘’。；;,，")


def _identity_has_filled_name(content: str) -> bool:
    for match in _IDENTITY_FILLED_NAME_RE.finditer(content):
        name = _clean_agent_name(match.group("name"))
        if name and not name.startswith("_("):
            return True
    return False


# ---------------------------------------------------------------------------
# Helper functions
# ---------------------------------------------------------------------------

DAILY_MEMORY_GUIDANCE = {
    "cn": (
        "每日记忆不会自动注入系统提示词。涉及今天、昨天、之前、继续、上次、记忆、偏好、历史"
        "等上下文时，先调用 `read_memory` 读取 `memory/daily_memory/YYYY-MM-DD.md`，"
        "或使用 `memory_search` 检索相关记忆。\n\n"
    ),
    "en": (
        "Daily memory is not automatically injected into the system prompt. When context involves "
        "today, yesterday, earlier, continue, last time, memory, preferences, history, or similar "
        "historical context, first call `read_memory` to read "
        "`memory/daily_memory/YYYY-MM-DD.md`, or use `memory_search` to retrieve relevant memories.\n\n"
    ),
}


# Resolved context-file content per path, keyed on the file's identity. These
# files (AGENT.md, SOUL.md, USER.md, ...) are re-read on every model call to be
# folded into the system prompt, but they hold an agent's identity and change
# about as often as its configuration does.
#
# Only LOCAL sys operations are cached. Under a sandbox the path names a file
# inside the sandbox, so a same-named file on the host would stamp content that
# was never read — the check below keeps that case on the uncached path rather
# than serving a wrong answer.
_CONTEXT_FILE_CACHE: dict[str, tuple[tuple[int, ...], str | None]] = {}
_CONTEXT_FILE_CACHE_LOCK = threading.Lock()


def _local_context_file_stamp(sys_operation, full_path: Path) -> tuple[int, ...] | None:
    """Return the identity a cached read of this context file is keyed on.

    Args:
        sys_operation: SysOperation the read will go through.
        full_path: Absolute path of the context file.

    Returns:
        File identity and timestamps for a local, stat-able file; None when the read is
        not local or the file cannot be stat'd, meaning it must not be cached.
    """
    if getattr(sys_operation, "mode", None) != OperationMode.LOCAL:
        return None
    try:
        stat_result = full_path.stat()
    except OSError:
        return None
    # A mounted workspace can replace the prewarm file at the same path with identical mtime and size.
    return (stat_result.st_dev, stat_result.st_ino, stat_result.st_ctime_ns,
            stat_result.st_mtime_ns, stat_result.st_size)


async def _read_context_file(
        sys_operation,
        workspace,
        file_key: str,
) -> str | None:
    """Read a single context file using sys_operation.

    The resolved result is cached against the file's mtime and size, so an
    unchanged file is not re-read on every model call. Both outcomes are cached:
    an unfilled template resolves to None just as durably as real content does.

    Args:
        sys_operation: SysOperation instance.
        workspace: Workspace instance.
        file_key: File identifier (e.g. "AGENT.md").

    Returns:
        File content string, or None if file doesn't exist or read fails.
    """
    if sys_operation is None:
        return None

    full_path: Path | None
    if file_key == WorkspaceNode.MEMORY_MD.value:
        memory_dir = workspace.get_node_path(WorkspaceNode.MEMORY)
        full_path = memory_dir / WorkspaceNode.MEMORY_MD.value if memory_dir else None
    else:
        full_path = workspace.get_node_path(file_key)

    if full_path is None:
        return None

    stamp = None
    if getattr(sys_operation, "mode", None) == OperationMode.LOCAL:
        stamp = await asyncio.to_thread(_local_context_file_stamp, sys_operation, full_path)
    cache_key = str(full_path)
    if stamp is not None:
        with _CONTEXT_FILE_CACHE_LOCK:
            cached = _CONTEXT_FILE_CACHE.get(cache_key)
        if cached is not None and cached[0] == stamp:
            return cached[1]

    resolved: str | None = None
    result = await sys_operation.fs().read_file(str(full_path))
    if result.code == 0 and result.data:
        content = result.data.content
        if file_key == WorkspaceNode.IDENTITY_MD.value and _identity_has_filled_name(content):
            resolved = content
        elif content and not _is_unfilled_template(content):
            resolved = content

    if stamp is not None and result.code == 0 and result.data is not None:
        with _CONTEXT_FILE_CACHE_LOCK:
            _CONTEXT_FILE_CACHE[cache_key] = (stamp, resolved)
    return resolved


async def _read_context_files(sys_operation, workspace, keys: list[str]) -> list[str | None]:
    """Read the fixed workspace files concurrently, preserving prompt order and sandbox semantics."""
    if getattr(sys_operation, "mode", None) != OperationMode.LOCAL:
        return [await _read_context_file(sys_operation, workspace, key) for key in keys]
    tasks = [asyncio.create_task(_read_context_file(sys_operation, workspace, key)) for key in keys]
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def _build_context_content(
        sys_operation,
        workspace,
        language: str = "cn",
        extra_content: Optional[str] = None,
        timezone: Optional[str] = None,
        *,
        include_daily_memory: bool = True,
) -> str:
    """Build the complete context file contents section.

    Args:
        sys_operation: SysOperation instance.
        workspace: Workspace instance.
        language: 'cn' or 'en'.
        extra_content: Optional content to append at the end (e.g. tools list).
        timezone: Kept for API compatibility. Daily memory is not read here.
        include_daily_memory: Whether to include the stable daily-memory guidance.

    Returns:
        Formatted context content string.
    """
    header = CONTEXT_HEADER.get(language, CONTEXT_HEADER["cn"])
    titles = CONTEXT_FILE_TITLES.get(language, CONTEXT_FILE_TITLES["cn"])

    parts = [header]

    contents = await _read_context_files(sys_operation, workspace, CONTEXT_FILES)
    for file_key, content in zip(CONTEXT_FILES, contents):
        if content is None:
            continue
        title = titles.get(file_key, f"## {file_key}")
        parts.append(f"{title}\n\n{content}\n\n")

    if language == "cn":
        parts.append("[以下文件仅在有实际内容时注入，空文件跳过]\n\n")
    else:
        parts.append(
            "[The following files are injected only when they contain real content; "
            "empty files are skipped]\n\n"
        )

    if include_daily_memory:
        parts.append(DAILY_MEMORY_GUIDANCE.get(language, DAILY_MEMORY_GUIDANCE["cn"]))

    if extra_content:
        parts.append(extra_content)

    return "".join(parts)


async def build_context_section(
        sys_operation,
        workspace,
        language: str = "cn",
        tools_content: Optional[str] = None,
        timezone: Optional[str] = None,
        *,
        include_daily_memory: bool = True,
) -> Optional["PromptSection"]:
    """Build a PromptSection for context files.

    Args:
        sys_operation: SysOperation instance.
        workspace: Workspace object with root_path attribute.
        language: 'cn' or 'en'.
        tools_content: Optional pre-rendered tools content string for the given language.
        timezone: Kept for API compatibility. Daily memory is not read here.
        include_daily_memory: Whether to include the stable daily-memory guidance.

    Returns:
        A PromptSection instance with context content, or None if workspace is None.
    """
    from openjiuwen.harness.prompts.builder import PromptSection

    if workspace is None:
        return None

    content = await _build_context_content(
        sys_operation,
        workspace,
        language,
        extra_content=tools_content,
        timezone=timezone,
        include_daily_memory=include_daily_memory,
    )

    return PromptSection(
        name=SectionName.CONTEXT,
        content={language: content},
        priority=80,
    )


async def build_context_file_sections(
        sys_operation,
        workspace,
        language: str = "cn",
) -> dict[str, "PromptSection"]:
    """Build one PromptSection per configured context file.

    Each section is named by ``CONTEXT_SECTION_BY_FILE`` so stable files can
    live in the system prompt while dynamic files can remain attachments.
    """
    from openjiuwen.harness.prompts.builder import PromptSection

    if workspace is None:
        return {}

    titles = CONTEXT_FILE_TITLES.get(language, CONTEXT_FILE_TITLES["cn"])
    sections: dict[str, PromptSection] = {}
    keys = [key for key in CONTEXT_FILES if key in CONTEXT_SECTION_BY_FILE]
    contents = await _read_context_files(sys_operation, workspace, keys)
    for file_key, content in zip(keys, contents):
        if content is None:
            continue
        section_name = CONTEXT_SECTION_BY_FILE[file_key]
        title = titles.get(file_key, f"## {file_key}")
        sections[section_name] = PromptSection(
            name=section_name,
            content={language: f"{title}\n\n{content}\n"},
            priority=80,
        )
    return sections


def _extract_task_tool_agent_lines(
        description: str,
        language: str = "cn",
) -> list[str]:
    """Extract available sub-agent lines from task_tool's tool description."""
    if not description:
        return []

    if language == "cn":
        marker = "可用代理类型及对应工具："
        stop_marker = "重要："
    else:
        marker = "Available agent types and the tools they have access to:"
        stop_marker = "Important:"

    if marker not in description:
        return []

    body = description.split(marker, 1)[1]
    if stop_marker in body:
        body = body.split(stop_marker, 1)[0]

    lines = []
    for raw_line in body.strip().splitlines():
        line = raw_line.strip()
        if not line:
            continue
        lines.append(line if line.startswith("- ") else f"- {line}")
    return lines


def normalize_tool_name_list(names: Iterable[str] | None) -> list[str]:
    """Strip, drop empty/non-str names, and dedupe while preserving first-seen order."""
    ordered: list[str] = []
    seen: set[str] = set()
    for name in names or []:
        if not isinstance(name, str):
            continue
        normalized = name.strip()
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        ordered.append(normalized)
    return ordered


def build_tools_content(
        ability_manager,
        language: str = "cn",
        hidden_tools: Optional[Iterable[str]] = None,
        allowed_tools: Optional[Iterable[str]] = None,
) -> Optional[str]:
    """Build tools list content string.

    Args:
        ability_manager: AbilityManager instance (or None).
        language: 'cn' or 'en'.
        hidden_tools: Extra tool names to omit from the tools prompt section.
            Merged with the built-in cron_* hide set. Callers supply this list
            explicitly (product adapters / config); it is not read from rails.
        allowed_tools: When set, only these tool names are rendered. Used by
            progressive/fixed-schema mode so deferred MCP registrations do not
            rewrite the system tools section mid-task (prefix-cache stability).
            Iteration order is preserved for leftover bullets that are not covered
            by the hardcoded preferred/group layout, so ability_manager registration
            order cannot reshuffle ``tools_search`` / ``invoke_tool`` / etc.

    Returns:
        Formatted tools content string, or None if no tools available.
    """
    if ability_manager is None:
        return None

    allowed: Optional[set[str]] = None
    allowed_order: Optional[list[str]] = None
    if allowed_tools is not None:
        allowed_order = normalize_tool_name_list(allowed_tools)
        allowed = set(allowed_order)

    tool_descriptions = {}
    for ability in ability_manager.list():
        if isinstance(ability, ToolCard) and ability.name and ability.description:
            if allowed is not None and ability.name not in allowed:
                continue
            tool_descriptions[ability.name] = ability.description

    if not tool_descriptions:
        return None

    hidden: set[str] = {
        "cron_list_jobs",
        "cron_get_job",
        "cron_create_job",
        "cron_update_job",
        "cron_delete_job",
        "cron_toggle_job",
        "cron_preview_job",
    }
    if hidden_tools:
        hidden.update(
            name.strip()
            for name in hidden_tools
            if isinstance(name, str) and name.strip()
        )

    grouped_labels = [
        (
            ("read_file", "write_file", "edit_file"),
            "read_file / write_file / edit_file" if language == "cn" else "read_file / write_file / edit_file",
            "文件读写编辑" if language == "cn" else "Read, write, and edit files",
        ),
        (
            ("glob", "list_files", "grep"),
            "glob / list_files / grep",
            "文件搜索" if language == "cn" else "Search files and file contents",
        ),
    ]
    memory_group = (
        ("memory_search", "memory_get", "write_memory", "edit_memory", "read_memory"),
        "memory_search / memory_get / write_memory / edit_memory / read_memory",
        "记忆系统" if language == "cn" else "Memory system",
    )

    summary_overrides_cn = {
        "paid_search": "付费联网搜索（配置 API 时优先使用）",
        "free_search": "免费搜索（DuckDuckGo 等）",
        "fetch_webpage": "抓取网页文本内容",
        "image_ocr": "读取图片中的文字",
        "visual_question_answering": "理解图片内容并回答问题",
        "audio_transcription": "转写音频文件",
        "audio_question_answering": "理解音频内容并回答",
        "audio_metadata": "识别音频时长和歌曲信息",
        "video_understanding": "分析视频内容",
        "session_new": "创建多个协程任务（子 agent 异步运行）",
        "session_cancel": "取消正在运行的协程",
        "session_list": "查看所有协程状态",
        "cron": "管理定时任务与提醒",
        "bash": "执行 Shell 命令",
        "code": "执行 Python 或 JavaScript 代码",
        "list_skill": "列出可用技能",
        "task_tool": "启动临时子代理处理复杂任务",
        "im_search": "检索学习范围内的 IM 原消息",
    }
    summary_overrides_en = {
        "paid_search": "Paid web search (preferred when configured)",
        "free_search": "Free web search",
        "fetch_webpage": "Fetch webpage text",
        "image_ocr": "Read text from images",
        "visual_question_answering": "Understand images and answer questions",
        "audio_transcription": "Transcribe audio",
        "audio_question_answering": "Understand audio and answer questions",
        "audio_metadata": "Identify audio duration and song metadata",
        "video_understanding": "Analyze video content",
        "session_new": "Create async sub-agent sessions",
        "session_cancel": "Cancel a running sub-agent session",
        "session_list": "List sub-agent session status",
        "cron": "Manage scheduled jobs and reminders",
        "bash": "Run shell commands",
        "code": "Run Python or JavaScript code",
        "list_skill": "List available skills",
        "task_tool": "Launch a temporary sub-agent for complex work",
        "im_search": "Search IM messages within the learning scope",
    }
    summary_overrides = summary_overrides_cn if language == "cn" else summary_overrides_en

    def _tool_summary(name: str) -> str:
        """Return concise tool summary with safe dict access."""
        return summary_overrides.get(name, tool_descriptions.get(name, "").strip())

    header = "# 可用工具" if language == "cn" else "# Available Tools"
    lines = [header, ""]
    rendered_names: set[str] = set()

    preferred_order = [
        "paid_search",
        "free_search",
        "fetch_webpage",
        "image_ocr",
        "visual_question_answering",
        "audio_transcription",
        "audio_question_answering",
        "audio_metadata",
        "video_understanding",
        "session_new",
        "session_cancel",
        "session_list",
        "cron",
    ]

    for name in preferred_order:
        if name in tool_descriptions and name not in hidden:
            lines.append(f"- {name}: {_tool_summary(name)}")
            rendered_names.add(name)

    for group_names, label, summary in grouped_labels:
        existing = [name for name in group_names if name in tool_descriptions and name not in hidden]
        if len(existing) == len(group_names):
            lines.append(f"- {label}: {summary}")
            rendered_names.update(existing)
        else:
            for name in existing:
                lines.append(f"- {name}: {_tool_summary(name)}")
                rendered_names.add(name)

    for name in ("bash", "code"):
        if name in tool_descriptions and name not in hidden and name not in rendered_names:
            lines.append(f"- {name}: {_tool_summary(name)}")
            rendered_names.add(name)

    if (
        "list_skill" in tool_descriptions
        and "list_skill" not in rendered_names
        and "list_skill" not in hidden
    ):
        lines.append(f"- list_skill: {_tool_summary('list_skill')}")
        rendered_names.add("list_skill")

    group_names, label, summary = memory_group
    existing = [name for name in group_names if name in tool_descriptions and name not in hidden]
    if len(existing) == len(group_names):
        lines.append(f"- {label}: {summary}")
        rendered_names.update(existing)
    else:
        for name in existing:
            lines.append(f"- {name}: {_tool_summary(name)}")
            rendered_names.add(name)

    if (
        "task_tool" in tool_descriptions
        and "task_tool" not in rendered_names
        and "task_tool" not in hidden
    ):
        lines.append(f"- task_tool: {_tool_summary('task_tool')}")
        rendered_names.add("task_tool")

    if language == "cn":
        lines.extend(
            [
                "",
                "## 工具调用去重规则",
                "",
                "- 调用工具前先检查本轮对话中是否已经用相同参数调用过同一工具；如果已有结果，优先基于已有结果继续推理，不要重复调用",
                "- 如果上一次工具结果为空、无匹配或没有提供新信息，不要用完全相同的参数再次调用；应调整查询条件、换用更合适的工具，或直接说明当前结果不足",
                "- 只有当任务确实需要分步执行、状态已经变化、参数不同，或前一次结果明确要求继续获取下一部分信息时，才可以再次调用同一工具",
            ]
        )
    else:
        lines.extend(
            [
                "",
                "## Tool Call Deduplication Rules",
                "",
                "- Before calling a tool, check whether the same tool has already been called with the same "
                "arguments in this turn; if a result already exists, reason from that result instead of "
                "repeating the call",
                "- If the previous tool result was empty, had no matches, or added no new information, do not "
                "call again with identical arguments; adjust the query, use a better-suited tool, or explain "
                "that the current result is insufficient",
                "- Call the same tool again only when the task genuinely requires multiple steps, state has "
                "changed, arguments differ, or the previous result clearly asks you to fetch the next part of "
                "the information",
            ]
        )

    if "bash" in rendered_names:
        if language == "cn":
            lines.extend(
                [
                    "",
                    "## bash 使用原则",
                    "",
                    "- 优先使用专用工具完成文件搜索、内容搜索、读取、编辑和写入，不要用 bash 替代 `glob` / `grep` / "
                    "`read_file` / `edit_file` / `write_file`",
                    "- 独立命令尽量并行调用；多步依赖命令才在单次调用里用 `&&` 串联，仅在不关心前序失败时才用 `;`",
                    "- 长时间运行命令使用 `background: true`，不要用 `sleep` 轮询等待",
                    "- 尽量使用绝对路径并避免频繁 `cd`；路径包含空格时使用双引号",
                    "- 执行破坏性 Git 操作前先考虑更安全的替代方案",
                ]
            )
        else:
            lines.extend(
                [
                    "",
                    "## bash Guidelines",
                    "",
                    "- Prefer dedicated tools for file search, content search, reading, editing, and writing "
                    "instead of using bash as a substitute for `glob` / `grep` / `read_file` / `edit_file` / "
                    "`write_file`",
                    "- Run independent commands in parallel; only chain dependent commands with `&&`, and "
                    "use `;` only when earlier failures do not matter",
                    "- Use `background: true` for long-running commands instead of polling with `sleep`",
                    "- Prefer absolute paths and avoid frequent `cd`; quote paths with spaces using double quotes",
                    "- Consider safer alternatives before destructive Git operations",
                ]
            )

    if "task_tool" in rendered_names:
        if language == "cn":
            lines.extend(
                [
                    "",
                    "## task_tool 使用原则",
                    "",
                    "- 任务复杂、多步骤、可独立执行时使用",
                    "- 独立任务尽量并行执行",
                    "- 简单任务直接执行，不使用子代理",
                ]
            )
            agent_lines = _extract_task_tool_agent_lines(
                tool_descriptions.get("task_tool", ""),
                language,
            )
            if agent_lines:
                lines.extend(["", "可用代理类型：", *agent_lines])
        else:
            lines.extend(
                [
                    "",
                    "## task_tool Guidelines",
                    "",
                    "- Use it for complex, multi-step, independent tasks",
                    "- Run independent tasks in parallel when possible",
                    "- Execute simple tasks directly without spawning a sub-agent",
                ]
            )
            agent_lines = _extract_task_tool_agent_lines(
                tool_descriptions.get("task_tool", ""),
                language,
            )
            if agent_lines:
                lines.extend(["", "Available agent types:", *agent_lines])

    if allowed_order is not None:
        leftover_names = [
            name
            for name in allowed_order
            if name in tool_descriptions and name not in rendered_names and name not in hidden
        ]
    else:
        leftover_names = [
            name
            for name in tool_descriptions
            if name not in rendered_names and name not in hidden
        ]

    for name in leftover_names:
        desc = tool_descriptions[name]
        compact_desc = desc.strip().splitlines()[0]
        lines.append(f"- {name}: {summary_overrides.get(name, compact_desc)}")

    return "\n".join(lines) + "\n"


def build_tools_section(
        ability_manager,
        language: str = "cn",
        hidden_tools: Optional[Iterable[str]] = None,
        allowed_tools: Optional[Iterable[str]] = None,
) -> Optional["PromptSection"]:
    """Build an independent PromptSection for tools (P:30).

    Args:
        ability_manager: AbilityManager instance (or None).
        language: 'cn' or 'en'.
        hidden_tools: Extra tool names to omit from the tools prompt section.
            Callers supply this list explicitly.
        allowed_tools: Optional allowlist; membership filters deferred tools and
            list order stabilizes leftover bullets — see ``build_tools_content``.

    Returns:
        A PromptSection instance, or None if no tools available.
    """
    from openjiuwen.harness.prompts.builder import PromptSection

    content = build_tools_content(
        ability_manager,
        language,
        hidden_tools=hidden_tools,
        allowed_tools=allowed_tools,
    )
    if not content:
        return None

    return PromptSection(
        name=SectionName.TOOLS,
        content={language: content},
        priority=30,
    )
