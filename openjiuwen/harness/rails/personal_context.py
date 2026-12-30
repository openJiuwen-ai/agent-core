# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Rail that exposes published PersonalContext search and a temporary root description."""

from __future__ import annotations

import asyncio
import os
import stat
import threading
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.llm import AssistantMessage, ToolMessage
from openjiuwen.core.foundation.tool import LocalFunction, ToolCard
from openjiuwen.core.single_agent.rail.base import (
    AgentCallbackContext,
    ModelCallInputs,
)
from openjiuwen.harness.prompts import PromptAttachmentKind, PromptAttachmentManager
from openjiuwen.harness.rails.base import DeepAgentRail

if TYPE_CHECKING:
    from openjiuwen.core.single_agent.ability_manager import AbilityManager
    from openjiuwen.harness.deep_agent import DeepAgent


_SECTION = "personal_context"
_SOURCE = "personal_context_rail"
_SEARCH_TOOL_NAME = "pcs_search"
_READ_TOOL_NAME = "pcs_read"
_CONFIG_FILENAME = "personal_context.yaml"
_MAX_CONFIG_BYTES = 4 * 1024 * 1024
_MAX_DESCRIPTION_CHARS = 3000
_MAX_DESCRIPTION_COUNT_BYTES = 2 * 1024 * 1024


def _warn(operation: str, exc: BaseException | None = None) -> None:
    """Write a bounded warning without exposing file contents or session data."""

    if exc is None:
        logger.warning("[PersonalContextRail] %s", operation)
    else:
        logger.warning("[PersonalContextRail] %s failed (%s)", operation, type(exc).__name__)


def _agent_use_enabled(config_path: Path) -> bool:
    """Read the fixed Agent-use switch without following unsafe config paths."""

    try:
        current = config_path
        while True:
            if current.is_symlink():
                return False
            parent = current.parent
            if parent == current:
                break
            current = parent

        with config_path.open("rb") as file:
            opened = os.fstat(file.fileno())
            if not stat.S_ISREG(opened.st_mode) or opened.st_size > _MAX_CONFIG_BYTES:
                return False
            payload = file.read(_MAX_CONFIG_BYTES + 1)
        if len(payload) > _MAX_CONFIG_BYTES:
            return False
        loaded = yaml.safe_load(payload.decode("utf-8"))
        if not isinstance(loaded, dict):
            return False
        enabled = loaded.get("agent_use_enabled")
        return isinstance(enabled, bool) and enabled
    except Exception:
        return False


def _messages_are_contiguous(messages: list[Any]) -> bool:
    """Check that every tool-call group remains adjacent to its tool results."""

    seen_ids: set[str] = set()
    pending_ids: set[str] = set()

    for message in messages:
        if pending_ids:
            if not isinstance(message, ToolMessage):
                return False
            tool_call_id = message.tool_call_id
            if not isinstance(tool_call_id, str) or not tool_call_id.strip():
                return False
            if tool_call_id not in pending_ids:
                return False
            pending_ids.remove(tool_call_id)
            continue

        if isinstance(message, ToolMessage):
            return False
        if not isinstance(message, AssistantMessage):
            continue

        tool_calls = message.tool_calls
        if not tool_calls:
            continue
        if not isinstance(tool_calls, (list, tuple)):
            return False

        current_ids: list[str] = []
        for tool_call in tool_calls:
            tool_call_id = getattr(tool_call, "id", None)
            if not isinstance(tool_call_id, str) or not tool_call_id.strip():
                return False
            if tool_call_id in seen_ids or tool_call_id in current_ids:
                return False
            current_ids.append(tool_call_id)
        seen_ids.update(current_ids)
        pending_ids.update(current_ids)

    return not pending_ids


def _read_description(path: Path) -> tuple[str, int] | None:
    """Count bounded descriptions and retain prefix access to larger legacy files."""

    path_stat = path.stat()
    if not stat.S_ISREG(path_stat.st_mode) or path.is_symlink():
        raise OSError("description path is not a regular file")
    read_chars = (_MAX_DESCRIPTION_CHARS + 1 if path_stat.st_size > _MAX_DESCRIPTION_COUNT_BYTES
                  else _MAX_DESCRIPTION_COUNT_BYTES + 1)
    with path.open("r", encoding="utf-8", errors="strict") as file:
        content = file.read(read_chars)
    if not content.strip():
        return None
    return content, path_stat.st_size


def _render_content(
    context_root: Path,
    description_path: Path,
    description: str,
    *,
    description_size_bytes: int,
) -> str:
    """Render the fixed, non-user-request attachment wrapper."""

    truncated = len(description) > _MAX_DESCRIPTION_CHARS
    body = description[:_MAX_DESCRIPTION_CHARS] if truncated else description
    if truncated:
        offset = body.count("\n")
        if description_size_bytes > _MAX_DESCRIPTION_COUNT_BYTES:
            total = f"根说明文件共 {description_size_bytes} 字节"
            continuation = f'read_file(file_path="{description_path.as_posix()}", offset={offset}, limit=200)'
        else:
            total = f"根说明共 {len(description)} 字符"
            continuation = f'pcs_read(file_path="description.md", offset={offset}, limit=200)'
        body += (
            f"\n\n[{total}，当前显示第 1 至 {len(body)} 字符，内容已截断。"
            f"继续读取请调用 {continuation}，offset 按行计算。]"
        )
    return (
        "# 主动上下文\n\n"
        "这是当前模型调用的临时运行时附件，不是新的用户请求；仅在与当前任务相关时使用。\n\n"
        f"- context_root: `{context_root}`\n"
        f"- description_path: `{description_path}`\n"
        f"- description_size_bytes: `{description_size_bytes}`\n"
        "- filesystem access: 从顶层 description.md 开始，按其中相对链接继续读取。"
        "优先使用 pcs_read 读取相对于 context_root 的路径，以记录知识使用时间；普通文件工具和 Bash 仍可使用。\n\n"
        "## 当前上下文说明\n\n"
        f"{body}"
    )


class PersonalContextRail(DeepAgentRail):
    """Register keyword search and attach ``description.md`` for each model call."""

    priority = 40

    def __init__(self, home: str | Path) -> None:
        super().__init__()
        self._home = Path(home).expanduser().resolve()
        self._config_path = self._home / _CONFIG_FILENAME
        self._context_root = self._home / "workspace" / "context"
        self._description_path = self._context_root / "description.md"
        self._attachment_manager: PromptAttachmentManager | None = None
        self._ability_manager: AbilityManager | None = None
        self._search_tool: LocalFunction | None = None
        self._read_tool: LocalFunction | None = None

    def init(self, agent: "DeepAgent") -> None:
        """Bind the agent managers and register search when Agent use is enabled."""

        ability_manager = getattr(agent, "ability_manager", None)
        if self._ability_manager is not ability_manager:
            self._sync_tools(False)
            self._ability_manager = ability_manager
        self._sync_tools(_agent_use_enabled(self._config_path))

        try:
            manager = getattr(agent, "prompt_attachment_manager", None)
        except Exception as exc:
            self._attachment_manager = None
            _warn("read attachment manager", exc)
            return
        if isinstance(manager, PromptAttachmentManager):
            self._attachment_manager = manager
        else:
            self._attachment_manager = None
            _warn("attachment manager unavailable")

    def uninit(self, agent: "DeepAgent") -> None:
        """Remove only our search tool and drop the bound manager references."""

        del agent
        self._sync_tools(False)
        self._ability_manager = None
        self._attachment_manager = None

    def _owns_search_tool(self, card: ToolCard | None = None) -> bool:
        return (
            self._ability_manager is not None
            and self._search_tool is not None
            and (card is None or self._search_tool.card is card)
            and self._ability_manager.get(_SEARCH_TOOL_NAME) is self._search_tool.card
        )

    def _sync_tools(self, enabled: bool) -> None:
        self._sync_search_tool(enabled)
        self._sync_read_tool(enabled)

    def _owns_read_tool(self, card: ToolCard | None = None) -> bool:
        return (
            self._ability_manager is not None
            and self._read_tool is not None
            and (card is None or self._read_tool.card is card)
            and self._ability_manager.get(_READ_TOOL_NAME) is self._read_tool.card
        )

    def _sync_read_tool(self, enabled: bool) -> None:
        manager = self._ability_manager
        if manager is None:
            return
        try:
            if not self._owns_read_tool():
                self._read_tool = None
            if not enabled:
                if self._read_tool is not None:
                    manager.remove_ability(_READ_TOOL_NAME)
                    self._read_tool = None
                return
            if manager.get(_READ_TOOL_NAME) is not None:
                return
            card = ToolCard(
                id=_READ_TOOL_NAME, name=_READ_TOOL_NAME,
                description=(
                    "Read a published PersonalContext Markdown page by its path relative to context_root, "
                    "including paths returned by pcs_search. Prefer this tool for PCS reads so successful "
                    "body reads update last-use time for capacity eviction. Navigation reads do not renew bodies. "
                    "Delegates to read_file. file_path (or legacy path) is relative to context_root; "
                    "offset skips lines, limit caps lines, omitted limit uses read_file defaults. "
                    "Use a search hit's offset to read near a match. A truncated knowledge page has an original "
                    "source entry; consult that source when the saved excerpt is insufficient. "
                    "Maximum page size is 2 MiB."
                ),
                input_params={
                    "type": "object",
                    "properties": {
                        "file_path": {"type": "string", "description": "Relative POSIX Markdown path."},
                        "path": {"type": "string", "description": "Legacy alias for file_path."},
                        "offset": {"type": "integer", "minimum": 0, "description": "Lines to skip, default 0."},
                        "limit": {"type": "integer", "minimum": 1, "description": "Maximum lines to return."},
                    },
                    "additionalProperties": False,
                },
                exposure="direct", idempotent=True,
            )
            tool = LocalFunction(card=card, func=partial(self._read, tool_card=card))
            if manager.add_ability(card, tool).added:
                self._read_tool = tool
        except Exception as exc:
            _warn("sync read tool", exc)

    async def _read(
        self, path: str | None = None, *, tool_card: ToolCard,
        file_path: str | None = None, offset: int = 0, limit: int | None = None,
    ) -> dict[str, object]:
        from openjiuwen.core.session import get_current_session
        from openjiuwen.harness.personal_context.agent_support import _make_sys_operation
        from openjiuwen.harness.personal_context.context_graph import context_page_path, read_context_graph_page
        from openjiuwen.harness.personal_context.context_pipeline import _assert_path_chain_no_symlinks
        from openjiuwen.harness.personal_context.context_usage import record_read
        from openjiuwen.harness.personal_context.path_safety import assert_existing_chain_is_plain
        from openjiuwen.harness.personal_context.status_codes import StatusCode, build_error
        from openjiuwen.harness.tools.filesystem import ReadFileTool

        cancelled = threading.Event()

        def allowed() -> bool:
            return (
                not cancelled.is_set() and _agent_use_enabled(self._config_path)
                and self._owns_read_tool(tool_card)
            )

        try:
            conflicting_paths = path is not None and file_path is not None and path != file_path
            if not allowed() or conflicting_paths:
                raise build_error(StatusCode.CONTEXT_PROACTIVE_STATE_INVALID, error_msg="PCS read is unavailable")
            relative = file_path if file_path is not None else path
            if not isinstance(relative, str) or ":" in relative:
                raise build_error(StatusCode.CONTEXT_PROACTIVE_STATE_INVALID, error_msg="file_path must be relative")
            await asyncio.to_thread(_assert_path_chain_no_symlinks, self._context_root)
            target = await asyncio.to_thread(context_page_path, self._home, f"page:{relative}")
            await asyncio.to_thread(assert_existing_chain_is_plain, target, stop=self._context_root)
            expected = await asyncio.to_thread(target.stat)
            reader = ReadFileTool(_make_sys_operation(self._context_root), "en")
            inputs = {"file_path": str(target)}
            if offset is not None:
                inputs["offset"] = offset
            if limit is not None:
                inputs["limit"] = limit
            output = await reader.invoke(inputs)
            result = {"path": relative, "success": output.success}
            if not output.success:
                result["error"] = output.error
            else:
                # read_file owns the window and its limits. Keep raw Markdown and
                # the full-page H1 for existing programmatic consumers, separately
                # from its numbered model presentation.
                page = await asyncio.to_thread(read_context_graph_page, self._home, f"page:{relative}")
                current = await asyncio.to_thread(target.stat)

                def identity(value):
                    return value.st_dev, value.st_ino, value.st_mtime_ns, value.st_size

                if identity(current) != identity(expected):
                    raise build_error(StatusCode.CONTEXT_PROACTIVE_STATE_INVALID,
                                      error_msg="PCS page changed during reading; retry the read")
                data = dict(output.data)
                presentation = data.pop("content", "")
                start = int(data.get("start_line", 1)) - 1
                count = int(data.get("line_count", 0))
                markdown = "".join(page["markdown"].splitlines(keepends=True)[start:start + count]) if count else ""
                result.update({**data, "file_path": relative, "node_id": page["node_id"], "title": page["title"],
                               "markdown": markdown})
                if not count:
                    result["content"] = presentation
                if count:
                    try:
                        session = get_current_session()
                        session_id = getattr(session, "session_id", None)
                        if callable(session_id):
                            session_id = session_id()
                        await asyncio.to_thread(
                            record_read, self._home, relative, allowed=allowed, markdown=page["markdown"],
                            session_id=session_id if isinstance(session_id, str) else None, expected=current,
                        )
                    except Exception as exc:
                        _warn("record read", exc)
            if (
                not await asyncio.to_thread(_agent_use_enabled, self._config_path)
                or not self._owns_read_tool(tool_card)
            ):
                raise build_error(
                    StatusCode.CONTEXT_PROACTIVE_STATE_INVALID,
                    error_msg="PersonalContext Agent use is disabled or the read tool is detached",
                )
            return {"context_root": str(self._context_root), **result}
        except asyncio.CancelledError:
            cancelled.set()
            raise

    def _sync_search_tool(self, enabled: bool) -> None:
        manager = self._ability_manager
        if manager is None:
            return
        try:
            if not self._owns_search_tool():
                self._search_tool = None
            if not enabled:
                if self._search_tool is not None:
                    manager.remove_ability(_SEARCH_TOOL_NAME)
                    self._search_tool = None
                return
            if manager.get(_SEARCH_TOOL_NAME) is not None:
                return
            card = ToolCard(
                id=_SEARCH_TOOL_NAME,
                name=_SEARCH_TOOL_NAME,
                description=(
                    "Search published PersonalContext knowledge by keywords, using the same search as the graph UI. "
                    "Returns up to 10 titles, relative paths and snippets. Prefer pcs_read with the returned path "
                    "to read the page and record usage; existing file-reading tools remain allowed. "
                    "Supports keywords only, not source or time filters."
                ),
                input_params={
                    "type": "object",
                    "properties": {"query": {"type": "string", "description": "Non-empty search keywords."}},
                    "required": ["query"],
                    "additionalProperties": False,
                },
                exposure="direct",
                idempotent=True,
            )
            tool = LocalFunction(card=card, func=partial(self._search, tool_card=card))
            if manager.add_ability(card, tool).added:
                self._search_tool = tool
        except Exception as exc:
            _warn("sync search tool", exc)

    async def _search(self, query: str, *, tool_card: ToolCard) -> dict[str, object]:
        # Import lazily: the PersonalContext package also imports harness rails.
        from openjiuwen.harness.personal_context.context_graph import search_context_graph
        from openjiuwen.harness.personal_context.status_codes import StatusCode, build_error

        if not await asyncio.to_thread(_agent_use_enabled, self._config_path) or not self._owns_search_tool(tool_card):
            raise build_error(
                StatusCode.CONTEXT_PROACTIVE_STATE_INVALID,
                error_msg="PersonalContext Agent use is disabled or the search tool is detached",
            )
        if not isinstance(query, str) or not query.strip():
            raise build_error(StatusCode.CONTEXT_PROACTIVE_STATE_INVALID, error_msg="query must be a non-empty string")
        result = await asyncio.to_thread(search_context_graph, self._home, query.strip())
        # A switch-off or detach during disk I/O must not return stale results.
        if not await asyncio.to_thread(_agent_use_enabled, self._config_path) or not self._owns_search_tool(tool_card):
            raise build_error(
                StatusCode.CONTEXT_PROACTIVE_STATE_INVALID,
                error_msg="PersonalContext Agent use is disabled or the search tool is detached",
            )
        return {"context_root": str(self._context_root), **result}

    async def before_invoke(self, ctx: AgentCallbackContext) -> None:
        """Refresh registration before the ReAct loop builds its tool catalog."""

        del ctx
        enabled = await asyncio.to_thread(_agent_use_enabled, self._config_path)
        self._sync_tools(enabled)

    async def _clear_section(self, ctx: AgentCallbackContext) -> bool:
        manager = self._attachment_manager
        if manager is None:
            return False
        try:
            writer = manager.bind_context(ctx)
            await writer.clear_section(_SECTION)
            return True
        except Exception as exc:
            _warn("clear attachment section", exc)
            return False

    async def before_model_call(self, ctx: AgentCallbackContext) -> None:
        """Clear stale context and attach the current description when safe."""

        writer = None
        if self._attachment_manager is not None:
            try:
                writer = self._attachment_manager.bind_context(ctx)
                await writer.clear_section(_SECTION)
            except Exception as exc:
                _warn("clear attachment section", exc)
                writer = None

        owned_search = self._owns_search_tool()
        owned_read = self._owns_read_tool()
        try:
            agent_use_enabled = await asyncio.to_thread(_agent_use_enabled, self._config_path)
        except Exception as exc:
            _warn("read runtime switch", exc)
            agent_use_enabled = False
        self._sync_tools(agent_use_enabled)
        if not agent_use_enabled and isinstance(ctx.inputs, ModelCallInputs):
            if ctx.inputs.tools is not None:
                removed = (
                    ({_SEARCH_TOOL_NAME} if owned_search else set())
                    | ({_READ_TOOL_NAME} if owned_read else set())
                )
                ctx.inputs.tools = [tool for tool in ctx.inputs.tools if tool.name not in removed]

        if writer is None or not agent_use_enabled:
            return

        inputs = ctx.inputs
        if not isinstance(inputs, ModelCallInputs):
            return
        messages = inputs.messages
        if not isinstance(messages, list) or not messages or not _messages_are_contiguous(messages):
            return

        try:
            description_result = await asyncio.to_thread(_read_description, self._description_path)
        except Exception as exc:
            _warn("read description", exc)
            return
        if description_result is None:
            return
        description, description_size_bytes = description_result

        content = _render_content(
            self._context_root,
            self._description_path,
            description,
            description_size_bytes=description_size_bytes,
        )
        try:
            await writer.add_section(
                section=_SECTION,
                content=content,
                kind=PromptAttachmentKind.RUNTIME,
                source=_SOURCE,
                priority=self.priority,
                content_kind="text/markdown",
            )
        except Exception as exc:
            _warn("add attachment section", exc)

    async def after_model_call(self, ctx: AgentCallbackContext) -> None:
        """Clear the temporary attachment after a model call."""

        await self._clear_section(ctx)

    async def after_invoke(self, ctx: AgentCallbackContext) -> None:
        """Clear the temporary attachment when the whole invoke finishes."""

        await self._clear_section(ctx)


__all__ = ["PersonalContextRail"]
