# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Ask a PPT agent to rewrite when its structured output fails validation."""

from __future__ import annotations

import json
import re
from inspect import isawaitable
from pathlib import Path
from typing import Any, Callable

from pydantic import ValidationError

from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.thought import invoke_with_thought
from openjiuwen.rsi.artifact_rsi.ppt_opt.html_pages import page_files

_ATTEMPTS = 3
_EXCERPT = 8000
_SLIDE_CLASS = re.compile(r"""class\s*=\s*["'][^"']*\bslide\b""", re.IGNORECASE)
_SCRIPT = re.compile(r"<\s*script\b", re.IGNORECASE)
_DISPLAY_CONTENTS = re.compile(r"display\s*:\s*contents\b", re.IGNORECASE)

Validate = Callable[[Any], Any]


def repair_message(original: str, previous: str, error: str, format_hint: str) -> str:
    """Return the next user message: the task, the bad output, and the required format."""
    excerpt = previous.strip()
    if len(excerpt) > _EXCERPT:
        excerpt = excerpt[:_EXCERPT] + "\n[上次输出已截断]"
    if not excerpt:
        excerpt = "（没有可读的输出）"
    return (
        f"{original}\n\n"
        "上次输出没有通过格式校验。\n"
        f"校验错误：{error}\n"
        "上次输出：\n"
        f"{excerpt}\n\n"
        f"{format_hint}\n"
        "只修正格式问题，保留已经正确的内容，按原要求重新交出完整结果。"
    )


async def invoke_until_valid(
    *,
    agent: Any,
    query: str,
    workspace: str | Path,
    conversation_id: str,
    validate: Validate,
    format_hint: str,
    preview: Callable[[Any], str],
    attempts: int = _ATTEMPTS,
) -> Any:
    """Run the agent until ``validate`` accepts the result, at most ``attempts`` times."""
    message = query
    last_error = ""
    for attempt in range(max(1, attempts)):
        result = await invoke_with_thought(
            agent,
            {"query": message, "conversation_id": conversation_id},
            workspace,
        )
        try:
            validated = validate(result)
            return await validated if isawaitable(validated) else validated
        except (ValueError, ValidationError, json.JSONDecodeError) as exc:
            last_error = str(exc)
            if attempt + 1 >= attempts:
                raise ValueError(f"格式校验未通过：{last_error}") from exc
            message = repair_message(query, preview(result), last_error, format_hint)
    raise ValueError(f"格式校验未通过：{last_error}")


def file_text(path: Path) -> str:
    """Read a written artifact for the retry message. Missing files are an empty preview."""
    if not path.is_file():
        return ""
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        return str(exc)


def require_html_pages(directory: Path) -> None:
    """Check the HTML page contract before a browser export."""
    files = page_files(directory)
    numbers = sorted(files)
    if not numbers or numbers != list(range(1, len(numbers) + 1)):
        raise ValueError("HTML 页必须从 page-1.pptx.html 开始连续编号且非空")
    if len(list(directory.glob("page-*.pptx.html"))) != len(files):
        raise ValueError("存在无效、空白或非规范命名的 HTML 页")
    for path in files.values():
        text = path.read_text(encoding="utf-8")
        if len(_SLIDE_CLASS.findall(text)) != 1:
            raise ValueError(f"{path.name}: 需要且只能有一个 class 为 slide 的元素")
        if "1920" not in text or "1080" not in text:
            raise ValueError(f"{path.name}: slide 必须是 1920×1080")
        if _SCRIPT.search(text):
            raise ValueError(f"{path.name}: 不要写 script")
        if _DISPLAY_CONTENTS.search(text):
            raise ValueError(f"{path.name}: 不要用 display:contents，零尺寸容器里的内容不会导出")


def require_repair_status(path: Path, issue_ids: set[str]) -> None:
    """Check the edit agent's repair report."""
    if not path.is_file():
        raise ValueError(f"缺少文件：{path.name}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path.name} 不是 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("修复情况必须是 JSON 对象")
    if not str(data.get("plan_id") or "").strip():
        raise ValueError("修复情况缺少 plan_id")
    items = data.get("items")
    if not isinstance(items, list):
        raise ValueError("修复情况的 items 必须是数组")
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("修复情况的每一项必须是对象")
        issue_id = str(item.get("issue_id") or "").strip()
        if not issue_id:
            raise ValueError("修复情况缺少 issue_id")
        if str(item.get("status") or "") not in {"fixed", "unresolved"}:
            raise ValueError("修复状态只能是 fixed 或 unresolved")
        seen.add(issue_id)
    missing = issue_ids - seen
    if missing:
        raise ValueError("修复情况缺少问题编号：" + "、".join(sorted(missing)))


__all__ = [
    "file_text",
    "invoke_until_valid",
    "repair_message",
    "require_html_pages",
    "require_repair_status",
]
