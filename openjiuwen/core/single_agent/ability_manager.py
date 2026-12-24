# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""AbilityManager Class Definition
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import tempfile
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import List, Any, Union, Optional, Tuple, Dict, Iterable, ClassVar

import anyio
from pydantic import BaseModel

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import AgentError
from openjiuwen.core.common.logging import logger
from openjiuwen.core.common.timing_log import emit_timing
from openjiuwen.core.foundation.llm import ToolMessage, ToolCall
from openjiuwen.core.foundation.llm.schema.tool_call import serialize_tool_call_arguments
from openjiuwen.core.foundation.tool import ToolInfo
from openjiuwen.core.foundation.tool.execution_context import invoke_with_context
from openjiuwen.core.foundation.tool import Tool
from openjiuwen.core.foundation.tool import ToolCard
from openjiuwen.core.foundation.tool import McpServerConfig
from openjiuwen.core.foundation.tool.name_sanitize import (
    is_llm_safe_tool_name,
    sanitize_llm_tool_name,
)
from openjiuwen.core.foundation.tool.mcp.base import McpToolCard
from openjiuwen.core.session.agent import Session
from openjiuwen.core.single_agent.rail.base import (
    AgentCallbackContext,
    AgentCallbackEvent,
    ToolCallInputs,
    rail,
)
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.core.workflow import WorkflowCard
from openjiuwen.core.single_agent.interrupt.exception import ToolInterruptException
from openjiuwen.core.session.agent import create_agent_session
from openjiuwen.core.single_agent.interrupt.state import INTERRUPT_AUTO_CONFIRM_KEY
from openjiuwen.core.single_agent.kv_cache import kv_cache_hooks
from openjiuwen.core.single_agent.tool_batch_concurrency import ToolBatchConcurrencyController

# Ability type definition
Ability = Union[ToolCard, WorkflowCard, AgentCard, McpServerConfig]

# Marker prefix for a tool call a rail vetoed before its body ran. Kept as a
# well-known literal so hosts and tests can recognise the placeholder instead
# of parsing free-form text; registered with the harness plain-error-prefix
# registry where that convention applies.
TOOL_SKIPPED_PREFIX = "[TOOL_SKIPPED]"

# Tag namespace for ability-owned tool domain sweeps. Must stay distinct from
# the card.id tag domain: DeepAgent._register_pending_mcps tags the MCP server
# and every one of its tools with ``self.card.id``, and the default ability
# owner id is also ``card.id`` (deep_agent._resolve_tool_owner_id), so a bare
# owner tag in teardown_tools would sweep shared/cross-cycle MCP tools out of
# the registry (dev-review CR-001).
_ABILITY_OWNER_TAG_PREFIX = "ability-owner:"

# Hard cap for a single tool message that enters the model context. A tool can
# return multi-megabyte text (failing shell command, full-disk scan, large file
# read); without a bound it is copied into every prompt, token-counted on the
# event loop, and may overflow the endpoint. Keep a head/tail preview with an
# omitted-count marker; the tool layer is responsible for persisting the full
# text (e.g. shell's ``<persisted-output>``). 0 disables the cap.
_DEFAULT_TOOL_MESSAGE_MAX_CHARS = 60_000
_TOOL_MESSAGE_PERSIST_DIR = Path(tempfile.gettempdir()) / "openjiuwen_tool_messages"


def _tool_message_max_chars() -> int:
    raw = os.getenv("OPENJIUWEN_TOOL_MESSAGE_MAX_CHARS")
    if raw is None or raw == "":
        return _DEFAULT_TOOL_MESSAGE_MAX_CHARS
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return _DEFAULT_TOOL_MESSAGE_MAX_CHARS
    return max(0, value)


def _persist_tool_message_text(text: str) -> str | None:
    """Persist the full text so a clipped middle stays recoverable."""
    try:
        content = text.encode("utf-8", errors="replace")
        digest = hashlib.sha256(content).hexdigest()[:12]
        _TOOL_MESSAGE_PERSIST_DIR.mkdir(parents=True, exist_ok=True)
        path = _TOOL_MESSAGE_PERSIST_DIR / f"tool_message_{digest}.txt"
        if not path.exists():
            path.write_bytes(content)
        return str(path)
    except OSError:
        return None


def _clip_tool_message_text(text: str) -> str:
    limit = _tool_message_max_chars()
    if limit <= 0 or len(text) <= limit:
        return text
    persisted = _persist_tool_message_text(text)
    saved = f"; full output saved to: {persisted}" if persisted else ""
    marker = (
        f"\n...[truncated {len(text) - limit} chars; "
        f"original {text.count(chr(10))} lines{saved}]...\n"
    )
    budget = limit - len(marker)
    if budget <= 0:
        return text[:limit]
    head_chars = (budget * 3) // 5
    tail_chars = budget - head_chars
    return f"{text[:head_chars]}{marker}{text[-tail_chars:] if tail_chars else ''}"


def _ability_owner_tag(owner_id: str) -> str:
    """Build the namespaced tag isolating ability-owner sweeps from card.id."""
    return f"{_ABILITY_OWNER_TAG_PREFIX}{owner_id}"


def illegal_tool_call_reason(tool_call: Any) -> Optional[str]:
    """Return a short reason if the model tool_call must not enter the execute loop.

    Empty name / missing tool_call_id corrupt permission persist, pairing, and
    downstream ModelArts validation — discard before BEFORE_TOOL_CALL rails.
    """
    name = str(getattr(tool_call, "name", None) or "").strip()
    tid = str(getattr(tool_call, "id", None) or "").strip()
    if not name:
        return "empty_tool_name"
    if not tid:
        return "empty_tool_call_id"
    return None


@dataclass
class AddAbilityResult:
    """Ability add result."""
    name: str
    added: bool
    reason: str = ""


class AbilityExecutionError(AgentError):
    """Unified exception for ability execution failures."""

    def __init__(
            self,
            status: StatusCode,
            *,
            msg: Optional[str] = None,
            details: Optional[Any] = None,
            cause: Optional[BaseException] = None,
            tool_message: Optional[ToolMessage] = None,
            **kwargs: Any,
    ):
        super().__init__(
            status=status,
            msg=msg,
            details=details,
            cause=cause,
            **kwargs,
        )
        self.tool_message = tool_message


# 单次 tool.invoke 的默认调用级超时上限(秒)。作为"工具自身无超时"时的
# 兜底,防止卡死的 tool.invoke 永久阻塞整轮 task_loop。工具可在
# ``ToolCard.properties["resilience"]["timeout_s"]`` 声明覆盖;声明 ``None``
# 表示豁免外层超时(完全交给工具内部超时管控)。
DEFAULT_TOOL_CALL_TIMEOUT: float = float(os.getenv("DEFAULT_TOOL_CALL_TIMEOUT", 300.0))

#: 参数预算上限及显式豁免的兜底秒数。参数路径另加收尾宽限，
#: 显式正数卡片预算仍按卡片执行。
MAX_TOOL_CALL_TIMEOUT_HARD_LIMIT: float = float(
    os.getenv("MAX_TOOL_CALL_TIMEOUT_HARD_LIMIT", "3600.0")
)

#: 外层调用期限相对工具自身 timeout 的收尾宽限(秒)。
#: 工具内部超时到点后还要杀进程树并排空管道(local/utils.py 超时路径的
#: ``_finish_readers(30)``)，外层若早于内层结束，调用方只会拿到一句没有
#: 任何输出的外层超时，已产出的 partial output 全部丢失。
TOOL_CALL_TIMEOUT_SETTLE_GRACE_S: float = float(
    os.getenv("TOOL_CALL_TIMEOUT_SETTLE_GRACE", "30.0")
)

#: 工具参数里声明"自身 timeout"的键名。毫秒键优先解析，避免裸 ``timeout``
#: 的毫秒值被当成秒(600ms 误判 600s)。
_TIMEOUT_ARG_KEYS_MS: Tuple[str, ...] = ("timeout_ms", "timeoutMs")
_TIMEOUT_ARG_KEYS_SECONDS: Tuple[str, ...] = ("timeout_seconds", "timeout_sec", "timeout")

#: 未知工具沿用 Relay 的裸 timeout 毫秒推断。bash / powershell / code 按工具契约使用秒。
_BARE_TIMEOUT_MS_THRESHOLD: float = 10_000.0
_SECONDS_TIMEOUT_TOOLS = frozenset({"bash", "powershell", "code"})

#: 工具消息文本中内联多模态载荷(data URL)的占位符。结果对象 ``data.multimodal``
#: 里的像素由 react_agent 提升为 user 消息的 image 块送达模型;消息文本里字符串化
#: 出现的同一份 base64 是冗余副本(按文本 token 计量可达百万级),统一替换为占位符。
_MULTIMODAL_PAYLOAD_PLACEHOLDER = "<multimodal payload omitted>"

#: 仅匹配 ``data:<mime>;base64,<payload>`` 数据 URL 形态(多模态载荷的传输编码);
#: 裸 base64 文本(无 data: 前缀)不匹配,不受消毒影响。
_MULTIMODAL_DATA_URL_RE = re.compile(
    r"data:[A-Za-z0-9.+-]+/[A-Za-z0-9.+-]+;base64,[A-Za-z0-9+/=]+"
)

#: 未知工具名错误附加给 LLM 的自纠提示,仅改错误文案、不改执行行为.
_UNKNOWN_TOOL_NAME_HINT = (
    " The tool name does not match any registered ability. Check the tools "
    "list of this request: if a tool with a similar name exists, retry with "
    "its exact name (this is a name mismatch, NOT a tool failure or an "
    "environment issue); if no such tool exists, proceed with a different "
    "approach."
)
# Outer-ceiling slack for MCP tools (issue #1976 review). The card budget is
# forwarded to the MCP client as its per-call deadline; the outer
# ``anyio.fail_after`` starts earlier, so with the same budget it would always
# expire first and cancel the client-side wait before it can report. The outer
# ceiling therefore exceeds the forwarded budget by this slack, so the client
# reports the precise timeout and the outer scope only guards a client that
# ignores its budget. The slack is a share of the budget, clamped to a floor
# (tiny budgets) and a ceiling (huge budgets), all in seconds.
MCP_OUTER_TIMEOUT_GRACE_SHARE: float = 0.1
MCP_OUTER_TIMEOUT_GRACE_MIN_SECONDS: float = 5.0
MCP_OUTER_TIMEOUT_GRACE_MAX_SECONDS: float = 60.0


class AbilityManager:
    """Agent Ability Manager

    Responsibilities:
    - Store available ability Cards for Agent (metadata only, no instances)
    - Provide add/remove/query interfaces for abilities
    - Convert Cards to ToolInfo for LLM usage
    - Execute ability calls (get instances from ResourceManager)
    """

    # File operations targeting the same path form one ordered execution lane.
    # This prevents read-modify-write tools such as edit_file from losing
    # updates when an LLM emits multiple calls for one file in a single turn.
    _FILE_PATH_TOOL_NAMES = frozenset({"read_file", "write_file", "edit_file"})

    _tool_batch_concurrency: ClassVar[Optional[ToolBatchConcurrencyController]] = None

    def __init__(self, owner_id: Optional[str] = None):
        self._tools: Dict[str, ToolCard] = {}
        self._workflows: Dict[str, WorkflowCard] = {}
        self._agents: Dict[str, AgentCard] = {}
        self._mcp_servers: Dict[str, McpServerConfig] = {}
        self._mcp_tool_allowlists: Dict[str, frozenset[str]] = {}
        self._context_engine = None
        # LLM-visible name -> registered raw key. Populated by list_tool_info
        # when a registered name is not LLM-safe (e.g. MCP connector tools with
        # dots, which OpenAI-compatible providers reject with a 400). Model
        # tool_calls are resolved back through it before execution; alias keys
        # never collide with raw keys because every raw key is pre-taken during
        # sanitization.
        self._llm_tool_aliases: Dict[str, str] = {}
        # Owner agent id used to qualify stateful tool ids on registration so
        # each agent owns an exclusive resource-manager entry.
        self._owner_id: Optional[str] = owner_id

    def set_owner_id(self, owner_id: Optional[str]) -> None:
        """Set the owner agent id used to qualify stateful tool ids."""
        self._owner_id = owner_id

    @classmethod
    def configure_tool_batch_concurrency(
        cls,
        controller: Optional[ToolBatchConcurrencyController],
    ) -> None:
        """Register batch-scoped tool concurrency controller (optional, host-provided).

        Registering a controller does **not** limit all ``execute`` / single-tool
        calls. Callers must enter ``tool_batch_scope`` (e.g. ReAct iteration or
        resume paths) so ``run_with_slot`` sees an active batch context.

        Thread-unsafe: call once at startup on the agent asyncio event loop.
        """
        cls._tool_batch_concurrency = controller

    @classmethod
    @asynccontextmanager
    async def tool_batch_scope(cls, session: Optional[Session]):
        """Re-entrant batch scope for one model-response tool batch.

        Required for policy limits to apply: ``run_with_slot`` is a no-op when
        no batch context is active (scope-outside execution is unlimited).
        """
        ctrl = cls._tool_batch_concurrency
        if ctrl is None:
            yield
            return
        async with ctrl.batch_scope(session_id=cls._session_label(session)):
            yield

    @staticmethod
    def _session_label(session: Optional[Session]) -> str:
        """Resolve a session id string for batch-scope logging.

        Fallback order matches jiuwenclaw agent Session (``get_session_id``),
        workflow sessions (``session_id()``), then generic attributes.
        """
        if session is None:
            return "-"

        sid_getter = getattr(session, "get_session_id", None)
        if callable(sid_getter):
            try:
                value = sid_getter()
                if value:
                    return str(value)
            except Exception as exc:
                logger.debug(
                    "Failed to read session id via get_session_id(): %s",
                    exc,
                )

        sid_attr = getattr(session, "session_id", None)
        if callable(sid_attr):
            try:
                value = sid_attr()
                if value:
                    return str(value)
            except Exception as exc:
                logger.debug(
                    "Failed to read session id via session_id(): %s",
                    exc,
                )
        elif sid_attr:
            return str(sid_attr)

        sid = getattr(session, "id", None)
        if sid:
            return str(sid)
        return "-"

    def set_mcp_tool_allowlist(
            self,
            mcp_server: McpServerConfig,
            tool_names: Optional[Iterable[str]],
    ) -> None:
        """Set a model-facing and execution allowlist for one MCP server.

        Tool names are the underlying MCP names, before AbilityManager adds
        its ``mcp_<server_name>_`` model-facing prefix. ``None`` removes the
        policy and restores the legacy unrestricted behavior; an empty
        iterable permits no tools from the server.
        """
        server_id = str(mcp_server.server_id or "").strip()
        if not server_id:
            raise ValueError("MCP server_id is required for a tool allowlist")

        if tool_names is None:
            self._mcp_tool_allowlists.pop(server_id, None)
            return

        normalized_names = frozenset(
            str(tool_name).strip()
            for tool_name in tool_names
            if str(tool_name).strip()
        )
        self._mcp_tool_allowlists[server_id] = normalized_names

    @staticmethod
    def _build_tool_message_content(result: Any) -> str:
        data = getattr(result, "data", None)
        error = getattr(result, "error", None)
        success = getattr(result, "success", None)

        if success is False and error:
            return _clip_tool_message_text(str(error))

        if isinstance(data, dict) and "content" in data:
            content = str(data.get("content") or "")
            if content:
                return _clip_tool_message_text(content)
            if success is True:
                path = data.get("path")
                suffix = f" path={path}" if path else ""
                return f"Tool succeeded but returned empty content.{suffix}"
            return ""

        # 无顶层 ``content`` 键的结果走字符串化兜底。消毒只对「携带 multimodal
        # 载荷」的结果生效：多文件 read_file 的 ``{'files': [...], 'multimodal':
        # [...]}`` 整体字符串化时,``multimodal`` 里的 base64 以纯文本进入上下文
        # 并随请求原样上线,按文本 token 计量可达百万级（2026-11-07 事故:5 张图
        # 5.4MB 文本触发端点 input token limit 拒收）。这类结果的像素有正规通道
        # （``data.multimodal`` → react_agent 提升出的 user 消息 image 块）,消息
        # 文本里的 base64 属于冗余副本,替换为占位符。
        # 普通工具（bash/code 等）的输出里出现的 data URL 是**数据本身**而非副本
        # ——stdout 输出 ``data:text/plain;base64,...``（构造 data URI 嵌 HTML、
        # base64 编解码任务等）没有其他多模态副本,清掉即丢数据。故无 multimodal
        # 字段的结果不做任何替换,逐字保留。仅命中 ``data:<mime>;base64,`` 数据
        # URL 形态,裸 base64 文本不受影响。
        multimodal = data.get("multimodal") if isinstance(data, dict) else None
        if isinstance(multimodal, list) and multimodal:
            fallback = str(result)
            if "base64," in fallback:
                return _clip_tool_message_text(
                    _MULTIMODAL_DATA_URL_RE.sub(_MULTIMODAL_PAYLOAD_PLACEHOLDER, fallback)
                )
        return _clip_tool_message_text(str(result))

    def set_context_engine(self, context_engine) -> None:
        self._context_engine = context_engine

    @staticmethod
    def _normalize_tool_calls(
            tool_call: Union[ToolCall, List[ToolCall]],
    ) -> List[ToolCall]:
        tool_calls: List[ToolCall] = []
        if isinstance(tool_call, list):
            tool_calls.extend(tool_call)
        elif isinstance(tool_call, ToolCall):
            tool_calls.append(tool_call)
        else:
            logger.warning(
                f"execute ability input tool call is invalid, {type(tool_call)}!"
            )
        return tool_calls

    @classmethod
    def _tool_execution_resource_key(cls, tool_call: ToolCall) -> Optional[str]:
        """Return the resource that must be accessed in tool-call order.

        Calls without a known resource return ``None`` and remain independently
        parallel.  File paths are normalized so equivalent spellings (case on
        Windows, ``..`` components, and slash variants) share one lane.
        """
        if tool_call.name not in cls._FILE_PATH_TOOL_NAMES:
            return None

        try:
            arguments, _ = cls._parse_tool_arguments_with_repair(tool_call.arguments)
        except ValueError:
            # Let normal tool execution surface the malformed-arguments error.
            return None
        if not isinstance(arguments, dict):
            return None

        file_path = arguments.get("file_path")
        if not isinstance(file_path, str) or not file_path.strip():
            return None

        normalized_path = os.path.normcase(
            os.path.abspath(os.path.expanduser(file_path.strip()))
        )
        return f"file:{normalized_path}"

    @staticmethod
    def _is_parallel_safe_tool_call(
            tool_call: ToolCall,
            tool_cards: Optional[Dict[str, ToolCard]] = None,
    ) -> bool:
        """Return whether a tool call may share an execution batch."""
        if tool_cards is None:
            return True
        tool_card = tool_cards.get(tool_call.name)
        if tool_card is None:
            return True
        return bool(getattr(tool_card, "parallel_safe", True))

    @classmethod
    async def _execute_resource_ordered_tool_tasks(
            cls,
            tool_calls: List[ToolCall],
            tasks: List[Any],
    ) -> List[Any]:
        """Run independent resources concurrently and each resource in order."""
        lanes: Dict[str, List[int]] = {}
        for index, single_tool_call in enumerate(tool_calls):
            resource_key = cls._tool_execution_resource_key(single_tool_call)
            # Unknown resources get a private lane and retain full parallelism.
            lane_key = resource_key or f"independent:{index}"
            lanes.setdefault(lane_key, []).append(index)

        async def _run_lane(indices: List[int]) -> List[Tuple[int, Any]]:
            lane_results: List[Tuple[int, Any]] = []
            for index in indices:
                try:
                    result = await tasks[index]
                except BaseException as exc:  # Match gather(return_exceptions=True).
                    result = exc
                lane_results.append((index, result))
            return lane_results

        lane_results = await asyncio.gather(
            *(_run_lane(indices) for indices in lanes.values()),
        )
        results: List[Any] = [None] * len(tasks)
        for lane_result in lane_results:
            for index, result in lane_result:
                results[index] = result
        return results

    @classmethod
    async def _execute_parallel_tool_tasks(
            cls,
            tool_calls: List[ToolCall],
            tasks: List[Any],
            tool_cards: Optional[Dict[str, ToolCard]] = None,
    ) -> List[Any]:
        """Run parallel-safe tools concurrently and non-safe tools exclusively.

        Parallel-safe batches still preserve the existing per-resource ordering
        rule, so repeated file operations for one path execute in model-emitted
        order while different resources can overlap. A non-parallel-safe tool
        forms a single-call barrier: earlier safe calls finish before it starts,
        and later calls wait until it completes.
        """
        results: List[Any] = [None] * len(tasks)
        batch_call_indices: List[int] = []

        async def _flush_parallel_batch() -> None:
            if not batch_call_indices:
                return
            batch_results = await cls._execute_resource_ordered_tool_tasks(
                [tool_calls[index] for index in batch_call_indices],
                [tasks[index] for index in batch_call_indices],
            )
            for index, result in zip(batch_call_indices, batch_results):
                results[index] = result
            batch_call_indices.clear()

        for index, single_tool_call in enumerate(tool_calls):
            if cls._is_parallel_safe_tool_call(single_tool_call, tool_cards):
                batch_call_indices.append(index)
                continue

            await _flush_parallel_batch()
            try:
                results[index] = await tasks[index]
            except BaseException as exc:  # Match gather(return_exceptions=True).
                results[index] = exc

        await _flush_parallel_batch()
        return results

    @staticmethod
    def _repair_tool_arguments_json(arguments: str) -> Optional[str]:
        text = arguments.strip()
        if not text:
            return None

        stack: List[str] = []
        in_string = False
        escape = False
        for char in text:
            if in_string:
                if escape:
                    escape = False
                elif char == "\\":
                    escape = True
                elif char == '"':
                    in_string = False
                continue

            if char == '"':
                in_string = True
                continue
            if char in "{[":
                stack.append(char)
                continue
            if char == "}":
                if not stack or stack[-1] != "{":
                    return None
                stack.pop()
                continue
            if char == "]":
                if not stack or stack[-1] != "[":
                    return None
                stack.pop()

        if in_string:
            return None
        if not stack:
            return text

        suffix = "".join("}" if opener == "{" else "]" for opener in reversed(stack))
        return f"{text}{suffix}"

    _JSON_STRING_RE = re.compile(r'"(?:[^"\\]|\\.)*"')
    _BARE_VALUE_RE = re.compile(
        r'(:\s*)'
        r'([^"\s\{\[\d\\\x00\.\-][^,}\]\x00]*)'
        r'(?=\s*[,}\]])'
    )

    @staticmethod
    def _repair_bare_text_values(text: str) -> Optional[str]:
        """Attempt to repair bare (unquoted) text values in a JSON-like string.

        Handles cases where the LLM outputs values without double quotes, e.g.
        ``{"tasks": scan all pages}`` → ``{"tasks": "scan all pages"}``.

        Strategy: mask quoted strings with placeholders so the regex only
        operates on structural positions, then restore.
        """
        stripped = text.strip()
        if not stripped:
            return None

        strings: List[str] = []

        def _save(m: "re.Match") -> str:
            strings.append(m.group(0))
            return f'\x00{len(strings) - 1}\x00'

        masked = AbilityManager._JSON_STRING_RE.sub(_save, stripped)

        def _quote(m: "re.Match") -> str:
            prefix = m.group(1)
            bare = m.group(2).rstrip()
            if bare in ('true', 'false', 'null'):
                return m.group(0)
            escaped = bare.replace('\\', '\\\\').replace('"', '\\"')
            return f'{prefix}"{escaped}"'

        repaired = AbilityManager._BARE_VALUE_RE.sub(_quote, masked)

        for i, s in enumerate(strings):
            repaired = repaired.replace(f'\x00{i}\x00', s)

        return repaired if repaired != stripped else None

    @classmethod
    def _parse_tool_arguments(cls, arguments: Any) -> Any:
        """Parse tool-call arguments into a dict.

        Raises ValueError with the JSON diagnostic and raw text when the
        model emits invalid JSON (e.g. unquoted bareword values). The caller
        surfaces this message back to the LLM so it can self-correct instead
        of silently receiving an empty argument dict.
        """
        parsed, _ = cls._parse_tool_arguments_with_repair(arguments)
        return parsed

    @classmethod
    def _parse_tool_arguments_with_repair(cls, arguments: Any) -> Tuple[Any, Optional[str]]:
        """Parse tool-call arguments and return any repaired JSON string."""
        if not isinstance(arguments, str):
            return arguments, None
        try:
            return json.loads(arguments), None
        except (json.JSONDecodeError, AttributeError, TypeError) as exc:
            repaired = cls._repair_tool_arguments_json(arguments)
            if repaired and repaired != arguments:
                try:
                    logger.warning("Recovered malformed tool arguments by balancing closing brackets")
                    return json.loads(repaired), repaired
                except (json.JSONDecodeError, TypeError):
                    pass
            bare_repaired = cls._repair_bare_text_values(repaired or arguments)
            if bare_repaired is not None:
                try:
                    logger.warning("Recovered malformed tool arguments by quoting bare text values")
                    return json.loads(bare_repaired), bare_repaired
                except (json.JSONDecodeError, TypeError):
                    pass
            raise ValueError(
                f"Invalid tool arguments JSON: {exc}. Raw arguments: {arguments!r}"
            ) from exc

    @staticmethod
    def _build_execution_error(
            tool_call: ToolCall,
            message: str,
    ) -> AbilityExecutionError:
        return AbilityExecutionError(
            status=StatusCode.AGENT_TOOL_EXECUTION_ERROR,
            msg=message,
            error_msg=message,
            tool_message=ToolMessage(
                content=_clip_tool_message_text(message),
                tool_call_id=tool_call.id,
            ),
        )

    @staticmethod
    def _resolve_call_timeout(
            tool_card: Optional[ToolCard],
    ) -> Optional[float]:
        """Resolve the per-call timeout for ``tool.invoke``.

        Override order:

        1. ``ToolCard.properties["resilience"]["timeout_s"]`` declared:
           ``None`` or non-positive → ``None`` (exempt, internal timeout governs);
           a positive number → that many seconds.
        2. absent / no ``resilience`` block → ``DEFAULT_TOOL_CALL_TIMEOUT``.

        ``ToolCard.idempotent`` is no longer consulted here. Whether a tool
        is retried on failure is owned by ``ToolCallResilienceRail``; the
        call-level timeout applies uniformly. An exempt (``None``) result
        is still bounded by ``MAX_TOOL_CALL_TIMEOUT_HARD_LIMIT`` at the call
        site to prevent indefinite hangs.

        Returning ``None`` means the caller passes it to
        ``anyio.fail_after(None)``, which is a no-op deadline.
        """
        properties = getattr(tool_card, "properties", None) if tool_card else None
        if not isinstance(properties, dict):
            return DEFAULT_TOOL_CALL_TIMEOUT
        resilience = properties.get("resilience")
        if not isinstance(resilience, dict):
            return DEFAULT_TOOL_CALL_TIMEOUT
        declared = resilience.get("timeout_s", "unset")
        if declared == "unset":
            return DEFAULT_TOOL_CALL_TIMEOUT
        if declared is None:
            return None
        if isinstance(declared, bool):
            return DEFAULT_TOOL_CALL_TIMEOUT
        try:
            value = float(declared)
        except (TypeError, ValueError, OverflowError):
            return DEFAULT_TOOL_CALL_TIMEOUT
        if not math.isfinite(value):
            return DEFAULT_TOOL_CALL_TIMEOUT
        return value if value > 0 else None

    @staticmethod
    def _timeout_seconds_from_args(tool_args: Any, tool_name: str = "") -> Optional[float]:
        """Read the caller-declared tool timeout from ``tool_args``, in seconds.

        Native bash, powershell and code use timeout in seconds.
        mcp_exec_command uses timeout_seconds. That value is the real budget of
        the call, so the outer deadline must be derived from it instead of
        falling back to ``DEFAULT_TOOL_CALL_TIMEOUT`` - otherwise a 420s script
        gets killed at 300s no matter what the caller asked for.

        Returns ``None`` when no usable timeout is declared.
        """
        if not isinstance(tool_args, dict):
            return None

        def _positive(raw_value: Any) -> Optional[float]:
            # bool is an int subclass; ``True`` must not become 1 second.
            if isinstance(raw_value, bool):
                return None
            if isinstance(raw_value, (int, float, str)):
                try:
                    parsed = float(raw_value)
                except (ValueError, OverflowError):
                    return None
                return parsed if math.isfinite(parsed) and parsed > 0 else None
            return None

        for key in _TIMEOUT_ARG_KEYS_MS:
            value_ms = _positive(tool_args.get(key))
            if value_ms is not None:
                return value_ms / 1000.0

        for key in _TIMEOUT_ARG_KEYS_SECONDS:
            value = _positive(tool_args.get(key))
            if value is None:
                continue
            if key == "timeout" and tool_name not in _SECONDS_TIMEOUT_TOOLS and value > _BARE_TIMEOUT_MS_THRESHOLD:
                return value / 1000.0
            return value
        return None

    @staticmethod
    def _resolve_call_timeout_for_args(
            tool_card: Optional[ToolCard],
            tool_args: Any,
    ) -> Optional[float]:
        """Resolve the outer call deadline for one invocation.

        Priority (highest first):

        1. ``ToolCard.properties["resilience"]["timeout_s"]`` declared as a
           **positive** number: that is the tool author's explicit call budget,
           so arguments never override it.
        2. A timeout declared in the arguments: the outer deadline becomes
           ``min(declared, HARD_LIMIT) + SETTLE_GRACE``. This also applies to
           cards that declare ``timeout_s = None`` ("exempt"): exemption means
           "do not use the 300s default", not "ignore the real budget". Deriving
           from the arguments is a *tighter* backstop than jumping to the 3600s
           hard limit, and the inner timeout still fires first.
        3. Card exempt and no argument timeout: ``None`` - the call site applies
           ``MAX_TOOL_CALL_TIMEOUT_HARD_LIMIT``.
        4. Nothing usable declared: ``DEFAULT_TOOL_CALL_TIMEOUT`` (unchanged).

        A malformed ``timeout_s`` (non-numeric) is *not* authoritative: it keeps
        the legacy "fall back to default" behaviour but must not shadow a real
        timeout declared in the arguments.
        """
        card_state = "unset"  # unset | positive | exempt | invalid
        card_value: Optional[float] = None
        properties = getattr(tool_card, "properties", None)
        if isinstance(properties, dict):
            resilience = properties.get("resilience")
            if isinstance(resilience, dict):
                declared_card = resilience.get("timeout_s", "unset")
                if declared_card != "unset":
                    if declared_card is None:
                        card_state = "exempt"
                    else:
                        try:
                            if isinstance(declared_card, bool):
                                raise ValueError("boolean timeout")
                            parsed_card = float(declared_card)
                            if not math.isfinite(parsed_card):
                                raise ValueError("non-finite timeout")
                        except (TypeError, ValueError, OverflowError):
                            card_state = "invalid"
                        else:
                            if parsed_card > 0:
                                card_state = "positive"
                                card_value = parsed_card
                            else:
                                card_state = "exempt"

        # A positive card declaration is authoritative and final.
        if card_state == "positive":
            return card_value

        declared = AbilityManager._timeout_seconds_from_args(tool_args, getattr(tool_card, "name", ""))
        if declared is not None:
            return min(declared, MAX_TOOL_CALL_TIMEOUT_HARD_LIMIT) + TOOL_CALL_TIMEOUT_SETTLE_GRACE_S

        if card_state == "exempt":
            # Exempt with no argument timeout -> no outer deadline here; the
            # caller applies the global hard limit.
            return None

        # unset / invalid -> legacy resolution (DEFAULT_TOOL_CALL_TIMEOUT).
        return AbilityManager._resolve_call_timeout(tool_card)

    @staticmethod
    def _describe_timeout_layer(tool_name: str, call_timeout: Optional[float],
                                tool_args: Any) -> str:
        """Build a self-correcting timeout message for the model.

        Production logs show the model re-running an identical long command
        right after an outer timeout (the 300s cap was invisible to it). The
        message must therefore name the limiting layer and point at the
        non-blocking escape hatch.
        """
        declared = AbilityManager._timeout_seconds_from_args(tool_args, tool_name)
        if declared is None:
            layer = "outer tool-call deadline; the arguments declared no timeout"
        elif declared > MAX_TOOL_CALL_TIMEOUT_HARD_LIMIT and (
            call_timeout == MAX_TOOL_CALL_TIMEOUT_HARD_LIMIT + TOOL_CALL_TIMEOUT_SETTLE_GRACE_S
        ):
            layer = (
                f"outer tool-call deadline, declared {declared:g}s capped at "
                f"{MAX_TOOL_CALL_TIMEOUT_HARD_LIMIT:g}s plus settle grace"
            )
        else:
            layer = (
                f"outer tool-call deadline, derived from the declared "
                f"{declared:g}s timeout plus settle grace"
            )
        return (
            f"Tool '{tool_name}' timed out after {call_timeout}s ({layer}). "
            "Do not re-run the same call synchronously: shrink the work, or use "
            "the tool's background/run_in_background mode and poll for the result."
        )

    @staticmethod
    def _build_tool_invoke_kwargs(
            tool: Any, call_timeout: float, *, budget_is_hard_limit: bool = False
    ) -> Dict[str, Any]:
        if isinstance(getattr(tool, "card", None), McpToolCard):
            if budget_is_hard_limit:
                grace = AbilityManager._mcp_timeout_grace(call_timeout)
                call_timeout -= min(grace, call_timeout / 2)
            return {"timeout": call_timeout}
        return {}

    @staticmethod
    def _mcp_timeout_grace(call_timeout: float) -> float:
        slack = call_timeout * MCP_OUTER_TIMEOUT_GRACE_SHARE
        return min(max(slack, MCP_OUTER_TIMEOUT_GRACE_MIN_SECONDS), MCP_OUTER_TIMEOUT_GRACE_MAX_SECONDS)

    @staticmethod
    def _resolve_outer_timeout(
            tool: Any,
            call_timeout: float,
            *,
            budget_is_hard_limit: bool = False,
    ) -> float:
        """Return the outer ``fail_after`` ceiling for one tool call.

        Ordinary tools keep the resolved budget unchanged. MCP tools, whose
        budget is forwarded to the client as its per-call deadline, get
        cleanup slack on top so the outer scope cannot cancel the client-side
        wait first (see ``MCP_OUTER_TIMEOUT_GRACE_SHARE``).

        ``budget_is_hard_limit`` marks an exempt tool bounded by
        ``MAX_TOOL_CALL_TIMEOUT_HARD_LIMIT``: that limit is absolute, so no
        slack is added to the outer scope. The client reserves grace inside it.
        """
        if budget_is_hard_limit:
            return call_timeout
        if not isinstance(getattr(tool, "card", None), McpToolCard):
            return call_timeout
        return call_timeout + AbilityManager._mcp_timeout_grace(call_timeout)

    @staticmethod
    def _wrapped_timeout_cause(
            tool: Any,
            error: BaseException,
    ) -> Optional[TimeoutError]:
        """Return the client-side ``TimeoutError`` that ``error`` wraps, if any.

        ``MCPTool.invoke`` wraps every failure of the underlying client in an
        error with status ``TOOL_MCP_EXECUTION_ERROR`` whose ``__cause__`` is
        that failure, so a timeout reported by the client reaches the outer
        ``except TimeoutError`` clause as a plain ``Exception``.

        Only that explicit wrapper and its explicit ``__cause__`` are
        accepted, and the client failure itself must be the ``TimeoutError``.
        The implicit ``__context__`` is deliberately ignored: a client that
        recovers from a transport timeout and then raises a business error
        carries the stale timeout as ``__context__``, and that error must
        keep its own text.

        Only tools whose budget was forwarded (MCP tools) are unwrapped:
        for them a ``TimeoutError`` from the client is a call-level timeout.
        Other tools keep their error contract untouched.
        """
        if not isinstance(getattr(tool, "card", None), McpToolCard):
            return None
        if getattr(error, "status", None) is not StatusCode.TOOL_MCP_EXECUTION_ERROR:
            return None
        cause = error.__cause__
        if not isinstance(cause, TimeoutError):
            return None
        return cause

    @staticmethod
    def _timeout_error_message(
            tool_name: str,
            call_timeout: float,
            timeout: TimeoutError,
    ) -> str:
        """Build the model-facing text of a timeout reported by the MCP client.

        The generic text always comes first and names the declared budget, so
        callers that parse ``timed out after Ns`` and the retry rail's
        "timed out" marker keep working. The client's own message, when it
        has one, is appended as the precise cause; a bare ``TimeoutError``
        (streamable-http, SSE) adds nothing rather than an empty fragment.
        """
        message = f"Tool '{tool_name}' timed out after {call_timeout}s"
        client_message = str(timeout).strip()
        if not client_message:
            return message
        return f"{message} ({client_message})"

    @staticmethod
    def _get_stream_writer_manager(session: Session) -> Any:
        try:
            return session._inner.stream_writer_manager()  # pylint: disable=protected-access
        except AttributeError:
            return None

    def add(
            self,
            ability: Union[Ability, List[Ability]]
    ) -> Union[AddAbilityResult, List[AddAbilityResult]]:
        """Add an ability

        Args:
            ability: Ability Card to add

        Returns:
            AddAbilityResult for single ability input,
            or List[AddAbilityResult] for list input
        """

        def add_single_ability(_ability: Ability) -> AddAbilityResult:
            if isinstance(_ability, ToolCard):
                existing = self._tools.get(_ability.name)
                if existing is not None and existing.id == _ability.id:
                    # Same registry id: this is a re-registration of one logical
                    # tool (a rail rebinding its own instance after a
                    # reconfigure, or two rails contributing the same ability),
                    # not an ambiguous name conflict. ``add_ability`` binds the
                    # resource with ``refresh=True``, so the newest instance
                    # already won; store its card too, otherwise the exposed
                    # description would describe a different object than the one
                    # that executes.
                    logger.debug(
                        f"Tool ability re-registered: "
                        f"name='{_ability.name}', id='{_ability.id}'. "
                        f"Rebind to the new ability."
                    )
                    self._tools[_ability.name] = _ability
                    return AddAbilityResult(
                        name=_ability.name,
                        added=True,
                        reason="refreshed_tool",
                    )
                if existing is not None:
                    logger.warning(
                        f"Duplicate tool ability detected: "
                        f"name='{_ability.name}', "
                        f"existing_id='{existing.id}', "
                        f"new_id='{_ability.id}'. "
                        f"Keep existing ability and skip new one."
                    )
                    return AddAbilityResult(
                        name=_ability.name,
                        added=False,
                        reason="duplicate_tool",
                    )
                self._tools[_ability.name] = _ability
                return AddAbilityResult(
                    name=_ability.name,
                    added=True,
                    reason="added_tool",
                )

            elif isinstance(_ability, WorkflowCard):
                existing = self._workflows.get(_ability.name)
                if existing is not None:
                    logger.warning(
                        f"Duplicate workflow ability detected: "
                        f"name='{_ability.name}', "
                        f"existing_id='{existing.id}', "
                        f"new_id='{_ability.id}'. "
                        f"Keep existing ability and skip new one."
                    )
                    return AddAbilityResult(
                        name=_ability.name,
                        added=False,
                        reason="duplicate_workflow",
                    )
                self._workflows[_ability.name] = _ability
                return AddAbilityResult(
                    name=_ability.name,
                    added=True,
                    reason="added_workflow",
                )

            elif isinstance(_ability, AgentCard):
                existing = self._agents.get(_ability.name)
                if existing is not None:
                    logger.warning(
                        f"Duplicate agent ability detected: "
                        f"name='{_ability.name}', "
                        f"existing_id='{existing.id}', "
                        f"new_id='{_ability.id}'. "
                        f"Keep existing ability and skip new one."
                    )
                    return AddAbilityResult(
                        name=_ability.name,
                        added=False,
                        reason="duplicate_agent",
                    )
                self._agents[_ability.name] = _ability
                return AddAbilityResult(
                    name=_ability.name,
                    added=True,
                    reason="added_agent",
                )

            elif isinstance(_ability, McpServerConfig):
                existing = self._mcp_servers.get(_ability.server_name)
                if existing is not None:
                    logger.warning(
                        f"Duplicate MCP server ability detected: "
                        f"name='{_ability.server_name}', "
                        f"existing_id='{existing.server_id}', "
                        f"new_id='{_ability.server_id}'. "
                        f"Keep existing ability and skip new one."
                    )
                    return AddAbilityResult(
                        name=_ability.server_name,
                        added=False,
                        reason="duplicate_mcp_server",
                    )
                self._mcp_servers[_ability.server_name] = _ability
                return AddAbilityResult(
                    name=_ability.server_name,
                    added=True,
                    reason="added_mcp_server",
                )

            logger.warning(f"Unknown ability type: {type(_ability)}")
            return AddAbilityResult(
                name=getattr(_ability, "name", str(type(_ability))),
                added=False,
                reason="unknown_ability_type",
            )

        if isinstance(ability, list):
            return [add_single_ability(item) for item in ability]

        return add_single_ability(ability)

    @staticmethod
    def qualify_tool_id(card: ToolCard, owner_id: Optional[str]) -> str:
        """Return the registry id for a tool given its card and owning agent id.

        Stateless tools keep their bare ``card.id`` (shared singleton across
        agents). Stateful tools are qualified as ``f"{card.name}_{owner_id}"``
        so each agent owns an independent registration. Falls back to
        ``card.name`` when ``card.id`` is empty, and to the bare id when
        ``owner_id`` is missing (no per-agent qualification).
        """
        if card.stateless or not owner_id:
            return card.id or card.name
        return f"{card.name}_{owner_id}"

    def add_ability(self, card: ToolCard, resource: Tool) -> AddAbilityResult:
        """Register an executable tool ability (card + concrete instance).

        Single entry point that keeps the ability-manager card id and the
        resource-manager registration key consistent, branching on whether the
        tool holds per-agent state:

        - Stateful (``card.stateless`` is False, the default): the tool is owned
            exclusively by this agent. The card id is rewritten to
            ``f"{card.name}_{owner_id}"`` (derived from the name so a
            pre-qualified id is idempotently normalized) and the instance is
            (re)bound in the resource manager with ``refresh=True`` so a later
            owner of the same id wins.
        - Stateless (``card.stateless`` is True): the tool is a shared
            module-level singleton. The bare id is kept and the resource-manager
            add is an idempotent ``skip_if_exists`` no-op.

        Args:
            card: The tool card to register (``card`` is the same object as
                ``resource.card`` for agent-owned tools).
            resource: The concrete tool instance backing the card.

        Returns:
            The ability-manager add result for the (possibly id-rewritten) card.
        """
        from openjiuwen.core.runner import Runner

        if card.stateless:
            Runner.resource_mgr.add_tool(resource, skip_if_exists=True)
            return self.add(card)

        if self._owner_id:
            card.id = self.qualify_tool_id(card, self._owner_id)
            # Tag with the namespaced owner tag so teardown_tools can drop the
            # whole owner domain in one sweep, including forms registered
            # outside this method (issue#5240: session-suffixed ids never
            # unregistered). Never the bare owner id: that equals card.id by
            # default, which is also the MCP registration tag domain.
            Runner.resource_mgr.add_tool(
                resource, refresh=True, tag=_ability_owner_tag(self._owner_id)
            )
        else:
            Runner.resource_mgr.add_tool(resource, refresh=True)
        return self.add(card)

    def remove_ability(self, name: Union[str, List[str]]) -> None:
        """Remove tool ability(ies) by name from this manager and the resource manager.

        Mirrors :meth:`add_ability`: stateful tools are removed from the resource
        manager by their agent-qualified id; stateless (shared) tools are dropped
        from this manager only, leaving the shared resource-manager entry for
        other agents still using it.
        """
        from openjiuwen.core.runner import Runner

        names = name if isinstance(name, list) else [name]
        for item in names:
            card = self._tools.get(item)
            self.remove(item)
            if card is None or card.stateless:
                continue
            Runner.resource_mgr.remove_tool(card.id)

    def teardown_tools(self) -> None:
        """Drop this owner's agent-qualified stateful tools from the resource manager.

        Round-end teardown calls this so a stopped agent does not leave its
        per-agent (stateful) tool instances registered in the process-global
        resource manager. Without it the next run cycle rebuilds a fresh agent
        and re-registers every tool over the stale id, and :meth:`add_ability`'s
        refresh path then logs a warning per residual id.

        Only tools this manager qualified with its own owner id
        (``card.id == f"{name}_{owner_id}"``) are removed; stateless shared
        singletons and externally-scoped tools (e.g. MCP server-scoped ids) are
        left in place for other agents still using them.
        """
        from openjiuwen.core.runner import Runner

        if not self._owner_id:
            return
        for name, card in list(self._tools.items()):
            if card.stateless or card.id != f"{name}_{self._owner_id}":
                continue
            self.remove(name)
            Runner.resource_mgr.remove_tool(card.id)
        # Sweep the namespaced owner-tag domain as a backstop: entries
        # registered with this owner's tag but not through this manager's
        # exact-id form (session-suffixed ids) otherwise never leave the
        # process-global registry (issue#5240). The namespace prefix keeps
        # the sweep away from the card.id tag domain, which MCP registration
        # also uses (dev-review CR-001).
        Runner.resource_mgr.remove_tool(
            tag=_ability_owner_tag(self._owner_id), skip_if_tag_not_exists=True
        )

    def _live_raw_keys(self) -> set:
        """Live raw ability keys across tools / workflows / agents."""
        return (
            set(self._tools.keys())
            | set(self._workflows.keys())
            | set(self._agents.keys())
        )

    def _gc_llm_tool_aliases(self) -> None:
        """Drop aliases whose raw key is gone or collides with a live raw key."""
        if self._llm_tool_aliases:
            raw_keys = self._live_raw_keys()
            self._llm_tool_aliases = {
                llm: raw for llm, raw in self._llm_tool_aliases.items()
                if raw in raw_keys and llm not in raw_keys
            }

    def remove(self, name: Union[str, List[str]]) -> Union[None, Ability, List[Ability]]:
        """Remove an ability by name

        Args:
            name: Ability name to remove

        Returns:
            Removed ability Card, or None if not found
        """
        if isinstance(name, str):
            removed = None
            if name in self._tools:
                removed = self._tools.pop(name, None)
            if name in self._workflows:
                removed = self._workflows.pop(name, None)
            if name in self._agents:
                removed = self._agents.pop(name, None)
            if name in self._mcp_servers:
                # Remove MCP server and its tools
                mcp_server = self._mcp_servers.pop(name, None)
                if mcp_server:
                    # Remove all tools belonging to this MCP server
                    server_id = mcp_server.server_id
                    tools_to_remove = [
                        tool_name for tool_name, tool_card in self._tools.items()
                        if tool_card.id and tool_card.id.startswith(f"{server_id}.")
                    ]
                    for tool_name in tools_to_remove:
                        self._tools.pop(tool_name, None)
                    self._mcp_tool_allowlists.pop(server_id, None)
                removed = mcp_server
            self._gc_llm_tool_aliases()
            return removed
        elif isinstance(name, list):
            result = []
            for item in name:
                removed = None
                if item in self._tools:
                    removed = self._tools.pop(item, None)
                if item in self._workflows:
                    removed = self._workflows.pop(item, None)
                if item in self._agents:
                    removed = self._agents.pop(item, None)
                if item in self._mcp_servers:
                    # Remove MCP server and its tools
                    mcp_server = self._mcp_servers.pop(item, None)
                    if mcp_server:
                        # Remove all tools belonging to this MCP server
                        server_id = mcp_server.server_id
                        tools_to_remove = [
                            tool_name for tool_name, tool_card in self._tools.items()
                            if tool_card.id and tool_card.id.startswith(f"{server_id}.")
                        ]
                        for tool_name in tools_to_remove:
                            self._tools.pop(tool_name, None)
                        self._mcp_tool_allowlists.pop(server_id, None)
                    removed = mcp_server
                result.append(removed)
            self._gc_llm_tool_aliases()
            return result
        else:
            return None

    def reorder_tools(self, ordered_names: List[str]) -> None:
        """Reorder registered tools to match the given preferred name order."""
        if not ordered_names or not self._tools:
            return
        preferred = [name for name in ordered_names if name in self._tools]
        if not preferred:
            return
        reordered: Dict[str, ToolCard] = {}
        for name in preferred:
            reordered[name] = self._tools[name]
        for name, card in self._tools.items():
            if name not in reordered:
                reordered[name] = card
        self._tools = reordered

    def get(self, name: str) -> Optional[Ability]:
        """Get an ability Card by name

        Args:
            name: Ability name (raw key, or an LLM-sanitized alias produced by
                ``list_tool_info``)

        Returns:
            Ability Card, or None if not found
        """
        if name in self._tools:
            return self._tools[name]
        if name in self._workflows:
            return self._workflows[name]
        if name in self._agents:
            return self._agents[name]
        if name in self._mcp_servers:
            return self._mcp_servers[name]
        # Alias fallback: a sanitized model name resolves back to the raw key
        # of a tool, workflow or agent. Raw keys win over aliases (see
        # _resolve_model_tool_call_names for the matching execute() rule).
        resolved = self._llm_tool_aliases.get(name)
        if resolved is not None:
            if resolved in self._tools:
                return self._tools[resolved]
            if resolved in self._workflows:
                return self._workflows[resolved]
            if resolved in self._agents:
                return self._agents[resolved]
        return None

    def list(self) -> List[Ability]:
        """List all ability Cards

        Returns:
            List of all ability Cards
        """
        abilities: List[Ability] = []
        abilities.extend(self._tools.values())
        abilities.extend(self._workflows.values())
        abilities.extend(self._agents.values())
        abilities.extend(self._mcp_servers.values())
        return abilities

    @staticmethod
    def _prioritize_paid_search(
            tool_items: List[Tuple[str, ToolCard]]
    ) -> List[Tuple[str, ToolCard]]:
        """Keep paid_search ahead of free_search when both tools are exposed."""
        names = [name for name, _ in tool_items]
        if "paid_search" not in names or "free_search" not in names:
            return tool_items
        paid_index = names.index("paid_search")
        free_index = names.index("free_search")
        if paid_index < free_index:
            return tool_items

        reordered = list(tool_items)
        paid_item = reordered.pop(paid_index)
        free_index = next(
            index for index, (name, _) in enumerate(reordered)
            if name == "free_search"
        )
        reordered.insert(free_index, paid_item)
        return reordered

    async def list_tool_info(
            self,
            names: Optional[List[str]] = None,
            mcp_server_name: Optional[str] = None
    ) -> List[ToolInfo]:
        """Get ToolInfo list (for LLM usage)

        Args:
            names: Filter by ability names (optional)
            mcp_server_name: Filter by MCP server name (optional)

        Returns:
            List of ToolInfo objects for LLM
        """
        tool_infos: List[ToolInfo] = []

        # LLM-safe exposure: model-facing names must match ^[a-zA-Z0-9_-]{1,64}$
        # (OpenAI function calling); MCP connector tools may legally carry dots
        # etc. Every raw key is pre-taken so a sanitized name can never shadow
        # or collide with any registered key or another sanitized name.
        if self._llm_tool_aliases:
            # Drop aliases whose raw key is gone, and aliases that now collide
            # with a live raw key: the raw registration wins (get()/execute()
            # precedence) and the aliased ability re-derives a fresh
            # digest-disambiguated name in the loops below.
            self._gc_llm_tool_aliases()
        # Seed taken names with every registered key EXCEPT MCP-server-owned
        # cards: the MCP branch below re-derives its exposed names on every
        # call and overwrites them in self._tools under the same key. A
        # previous round's own output must not look like a collision, or
        # sanitize would take the digest branch and drift the model-visible
        # name every ReAct round while leaking one dead key per round.
        # Intra-round collisions are still prevented by taken_names.add()
        # inside the loops below.
        taken_names: set = {
            name for name, tool_card in self._tools.items()
            if not self._is_tool_in_mcp_server(str(tool_card.id or ""))
        }
        taken_names.update(self._workflows.keys())
        taken_names.update(self._agents.keys())

        # Convert ToolCards to ToolInfo
        for name, tool_card in self._prioritize_paid_search(list(self._tools.items())):
            if names is None or name in names:
                id_in_tool_card = tool_card.id
                if not self._is_tool_in_mcp_server(id_in_tool_card):
                    llm_name = name
                    if not is_llm_safe_tool_name(llm_name):
                        llm_name = sanitize_llm_tool_name(llm_name, taken=taken_names)
                        self._llm_tool_aliases[llm_name] = name
                        taken_names.add(llm_name)
                        logger.warning(
                            "Sanitized non-LLM-safe tool name for model exposure: "
                            "raw=%r llm=%r tool_id=%r", name, llm_name, tool_card.id,
                        )
                    tool_info = ToolInfo(
                        name=llm_name,
                        description=tool_card.description or "",
                        parameters=tool_card.input_params or {}
                    )
                    tool_infos.append(tool_info)

        # Convert WorkflowCards to ToolInfo
        for name, workflow_card in self._workflows.items():
            if names is None or name in names:
                llm_name = name
                if not is_llm_safe_tool_name(llm_name):
                    llm_name = sanitize_llm_tool_name(llm_name, taken=taken_names)
                    self._llm_tool_aliases[llm_name] = name
                    taken_names.add(llm_name)
                    logger.warning(
                        "Sanitized non-LLM-safe workflow name for model exposure: "
                        "raw=%r llm=%r", name, llm_name,
                    )
                tool_info = ToolInfo(
                    name=llm_name,
                    description=workflow_card.description or "",
                    parameters=workflow_card.input_params or {}
                )
                tool_infos.append(tool_info)

        # Convert AgentCards to ToolInfo
        for name, agent_card in self._agents.items():
            if names is None or name in names:
                # Build parameters from input_params
                # input_params can be: None, dict (JSON Schema), or Type[BaseModel]
                if agent_card.input_params is None:
                    params = {"type": "object", "properties": {}, "required": []}
                elif isinstance(agent_card.input_params, dict):
                    # Already a JSON Schema dict, use directly
                    params = agent_card.input_params
                elif isinstance(agent_card.input_params, type) and issubclass(agent_card.input_params, BaseModel):
                    # BaseModel type, convert to JSON Schema
                    params = agent_card.input_params.model_json_schema()
                else:
                    # Fallback to default JSON Schema for unknown types
                    params = {"type": "object", "properties": {}, "required": []}

                llm_name = name
                if not is_llm_safe_tool_name(llm_name):
                    llm_name = sanitize_llm_tool_name(llm_name, taken=taken_names)
                    self._llm_tool_aliases[llm_name] = name
                    taken_names.add(llm_name)
                    logger.warning(
                        "Sanitized non-LLM-safe agent name for model exposure: "
                        "raw=%r llm=%r", name, llm_name,
                    )
                tool_info = ToolInfo(
                    name=llm_name,
                    description=agent_card.description or "",
                    parameters=params
                )
                tool_infos.append(tool_info)

        # Handle MCP servers if needed
        for mcp_server_name, mcp_server in self._mcp_servers.items():
            mcp_server_id = mcp_server.server_id
            from openjiuwen.core.runner import Runner
            if names is None:
                mcp_tool_infos = await Runner.resource_mgr.get_mcp_tool_infos(server_id=mcp_server_id)
                allowed_tool_names = self._mcp_tool_allowlists.get(mcp_server_id)
                for mcp_tool in mcp_tool_infos:
                    underlying_tool_name = mcp_tool.name
                    if allowed_tool_names is not None and underlying_tool_name not in allowed_tool_names:
                        continue
                    mcp_tool_id = f'{mcp_server_id}.{mcp_server_name}.{underlying_tool_name}'
                    # The id keeps the raw server/tool names for MCP invocation;
                    # only the model-facing name is sanitized. Prefixed names are
                    # usually already safe, but a server/tool name may itself
                    # carry dots or other illegal characters.
                    raw_model_name = f"mcp_{mcp_server_name}_{underlying_tool_name}"
                    mcp_tool_name = sanitize_llm_tool_name(raw_model_name, taken=taken_names)
                    if mcp_tool_name != raw_model_name:
                        logger.warning(
                            "Sanitized MCP tool name for model exposure: server=%r "
                            "tool=%r llm=%r tool_id=%r", mcp_server_name,
                            underlying_tool_name, mcp_tool_name, mcp_tool_id,
                        )
                    taken_names.add(mcp_tool_name)
                    # Copy instead of mutating in place: resource_mgr-owned
                    # ToolInfo objects must never be modified here (a cached
                    # or shared instance would compound the prefix per call).
                    exposed = mcp_tool.model_copy(update={"name": mcp_tool_name})
                    self._tools[mcp_tool_name] = ToolCard(id=mcp_tool_id, name=mcp_tool_name,
                                                          description=exposed.description,
                                                          input_params=exposed.parameters or {})
                    tool_infos.append(exposed)

        # Last line of defense: never hand a non-LLM-safe name to a provider —
        # strict APIs (OpenAI official, DeepSeek, ...) reject the whole request
        # with a 400 invalid 'tools[N].function.name'. Drop and report instead.
        safe_tool_infos: List[ToolInfo] = []
        for tool_info in tool_infos:
            if is_llm_safe_tool_name(tool_info.name):
                safe_tool_infos.append(tool_info)
            else:
                logger.error(
                    "Dropping tool with non-LLM-safe name (it would fail the whole "
                    "model request): name=%r", tool_info.name,
                )
        return safe_tool_infos

    def _is_registered_ability_key(self, name: str) -> bool:
        """True when ``name`` is a live raw key in any ability registry."""
        return (
            name in self._tools
            or name in self._workflows
            or name in self._agents
            or name in self._mcp_servers
        )

    def list_undeclared_tool_names(self, declared_tools: Optional[List[Any]] = None) -> List[str]:
        """Ability registry names callable this round but not declared in the
        model request's ``tools`` param.

        MCP connector tools registered in ``self._tools`` under a bare
        model-facing key are excluded from ``list_tool_info`` when the
        connector is not served by the resource manager, so the model may
        call them legally via prompt guidance or the ``tools_search`` /
        ``invoke_tool`` meta tools while the request's ``tools`` param never
        declares them. Observability reports this registry face so trace
        consumers can tell a legal undeclared call from a hallucinated
        tool name.

        ``declared_tools`` accepts the ToolInfo / dict items the model
        request carries in ``tools``. A declared name may be a sanitized
        alias of a raw registry key; the aliased raw key counts as declared.
        """
        declared = set()
        for tool in declared_tools or []:
            name = getattr(tool, "name", None)
            if name is None and isinstance(tool, dict):
                function = tool.get("function")
                if isinstance(function, dict):
                    name = function.get("name")
                if name is None:
                    name = tool.get("name")
            if name:
                declared.add(str(name))
        declared.update(
            raw
            for llm_name, raw in self._llm_tool_aliases.items()
            if llm_name in declared
        )
        registered = set(self._tools)
        registered.update(self._workflows)
        registered.update(self._agents)
        return sorted(registered - declared)

    def _resolve_model_tool_call_names(self, tool_calls: List[ToolCall]) -> List[ToolCall]:
        """Resolve model-facing sanitized names back to raw registered keys.

        Rewritten calls are returned as copies: the caller's ToolCall objects
        are shared with the assistant message stored in session history, and
        history must keep the sanitized names so later turns replay
        provider-legal names to the model. Raw registered keys always win
        over aliases (mirrors get() precedence): a tool registered later
        under a name equal to an existing alias must not be hijacked.
        """
        if not self._llm_tool_aliases:
            return tool_calls
        resolved: List[ToolCall] = []
        for single_tool_call in tool_calls:
            name = str(single_tool_call.name or "")
            raw_name = self._llm_tool_aliases.get(name)
            if raw_name is None or self._is_registered_ability_key(name):
                resolved.append(single_tool_call)
                continue
            resolved.append(single_tool_call.model_copy(update={"name": raw_name}))
        return resolved

    async def execute(
            self,
            ctx: AgentCallbackContext,
            tool_call: Union[ToolCall, List[ToolCall]],
            session: Session,
            parallel_tool_calls: bool = True,
            tag=None
    ) -> List[Tuple[Any, ToolMessage]]:
        """Execute ability call(s) with per-tool rail hooks.

        Get instance from Runner.resource_mgr by card info, execute and return

        Args:
            ctx: Shared callback context for tool-call lifecycle
            tool_call: Single tool call or list of tool calls
            session: Session instance

        Returns:
            List of (result, ToolMessage) tuples
        """
        tool_calls = self._normalize_tool_calls(tool_call)
        if not tool_calls:
            return []

        # Model-visible names may be LLM-sanitized forms of the registered raw
        # keys (see list_tool_info); resolve them back first so rails, MCP
        # allowlists and resource routing keep seeing raw names throughout.
        # The resolution copies (never mutates) the caller's ToolCall objects.
        tool_calls = self._resolve_model_tool_call_names(tool_calls)

        # Each tool call gets an isolated callback context to avoid races
        # between concurrent BEFORE/AFTER_TOOL_CALL hooks. ``extra`` stays the
        # invoke-level dict on purpose: rails keep invoke-scoped state there
        # (repeated-failure counters, skill shortlists) and rely on writes from
        # one call being visible to the next. Per-call vetoes therefore travel
        # on the context itself (``mark_tool_skipped``), not through ``extra``.
        tool_contexts: List[AgentCallbackContext] = []
        tasks = []
        for single_tool_call in tool_calls:
            tool_ctx = AgentCallbackContext(
                agent=ctx.agent,
                inputs=ToolCallInputs(
                    tool_call=single_tool_call,
                    tool_name=single_tool_call.name,
                    tool_args=single_tool_call.arguments,
                    react_iteration=int(
                        getattr(
                            ctx.inputs,
                            "react_iteration",
                            ctx.extra.get("_react_iteration", 0),
                        )
                        or 0
                    ),
                ),
                config=ctx.config,
                session=session,
                context=ctx.context,
                extra=ctx.extra,
            )
            # Propagate steering queue so after_tool_call
            # rails can push_steering() on the same queue.
            if ctx.steering_queue is not None:
                tool_ctx.bind_steering_queue(
                    ctx.steering_queue
                )
            tool_contexts.append(tool_ctx)
            illegal_reason = illegal_tool_call_reason(single_tool_call)
            if illegal_reason:
                tasks.append(
                    self._discard_illegal_tool_call(
                        tool_ctx, single_tool_call, illegal_reason
                    )
                )
            else:
                tasks.append(
                    self._execute_single_with_batch_slot(
                        ctx=tool_ctx,
                        tool_call=single_tool_call,
                        session=session,
                        tag=tag,
                    )
                )

        results = []
        if parallel_tool_calls:
            # Preserve parallelism across independent resources while executing
            # calls for the same file in model-emitted order. Tools marked as
            # non-parallel-safe execute as exclusive barriers within the turn.
            results = await self._execute_parallel_tool_tasks(
                tool_calls,
                tasks,
                tool_cards=self._tools,
            )
        else:
            # Execute all tool calls in sequence.
            for task in tasks:
                try:
                    result = await task
                except Exception as e:
                    result = e
                results.append(result)

        # Process results
        final_results: List[Tuple[Any, ToolMessage]] = []
        force_finish_requests: Dict[int, Dict[str, Any]] = {}
        for i, result in enumerate(results):
            tool_ctx = tool_contexts[i]
            if isinstance(result, BaseException):
                # Handle exception
                if isinstance(result, ToolInterruptException):
                    final_results.append((result, None))
                    continue

                if isinstance(result, asyncio.CancelledError):
                    tc = tool_calls[i]
                    error_msg = f"[Interrupted] Tool '{tc.name}' execution was cancelled by user."
                    logger.warning(error_msg)
                    tool_message = ToolMessage(
                        content=error_msg,
                        tool_call_id=tc.id,
                    )
                    final_results.append((None, tool_message))
                    continue

                error_msg = f"Ability execution error: {str(result)}"
                logger.error(error_msg)

                # Trigger TOOL_CALL_ERROR event for observability
                # This only affects telemetry collection, not business logic
                try:
                    from openjiuwen.core.runner import Runner
                    from openjiuwen.core.runner.callback.events import ToolCallEvents
                    tc = tool_calls[i]
                    await Runner.callback_framework.trigger(
                        ToolCallEvents.TOOL_CALL_ERROR,
                        tool_name=tc.name,
                        tool_id=tc.id,
                        error=result,
                    )
                except Exception as e:
                    logger.warning(f"Failed to trigger TOOL_CALL_ERROR event: {e}")

                from openjiuwen.harness.tools.base_tool import ToolOutput
                tool_result = ToolOutput(success=False, error=error_msg)
                tool_message = None
                if isinstance(tool_ctx.inputs, ToolCallInputs):
                    tool_result = tool_ctx.inputs.tool_result or tool_result
                    tool_message = tool_ctx.inputs.tool_msg

                if (
                        tool_message is None
                        and isinstance(result, AbilityExecutionError)
                ):
                    tool_message = result.tool_message

                if tool_message is None:
                    tool_message = ToolMessage(
                        content=_clip_tool_message_text(error_msg),
                        tool_call_id=tool_calls[i].id
                    )

                final_results.append((tool_result, tool_message))
                continue

            if result is None and tool_ctx.has_force_finish_request:
                finish = tool_ctx.consume_force_finish()
                force_finish_result = finish.result if finish is not None else {}
                force_finish_requests[i] = force_finish_result
                tool_result = None
                tool_msg = None
                if isinstance(tool_ctx.inputs, ToolCallInputs):
                    tool_result = (
                        tool_ctx.inputs.tool_result
                        if tool_ctx.inputs.tool_result is not None
                        else force_finish_result
                    )
                    tool_msg = tool_ctx.inputs.tool_msg

                if tool_msg is None:
                    tool_msg = ToolMessage(
                        content=_clip_tool_message_text(str(force_finish_result)),
                        tool_call_id=tool_calls[i].id,
                    )

                final_results.append((tool_result, tool_msg))
                continue

            if isinstance(result, dict):
                ff = tool_ctx.consume_force_finish()
                force_finish_result = ff.result if ff is not None else result
                force_finish_requests[i] = force_finish_result
                tool_msg = ToolMessage(
                    content=_clip_tool_message_text(str(force_finish_result)),
                    tool_call_id=tool_calls[i].id,
                )
                tool_result = force_finish_result
                if isinstance(tool_ctx.inputs, ToolCallInputs):
                    if tool_ctx.inputs.tool_result is not None:
                        tool_result = tool_ctx.inputs.tool_result
                    if tool_ctx.inputs.tool_msg is not None:
                        tool_msg = tool_ctx.inputs.tool_msg
                final_results.append((tool_result, tool_msg))
                continue

            # AFTER_TOOL_CALL rails can rewrite tool_result/tool_msg in ctx.inputs.
            if isinstance(tool_ctx.inputs, ToolCallInputs):
                tool_result = (
                    tool_ctx.inputs.tool_result
                    if tool_ctx.inputs.tool_result is not None
                    else result[0]
                )
                tool_msg = (
                    tool_ctx.inputs.tool_msg
                    if tool_ctx.inputs.tool_msg is not None
                    else result[1]
                )
                final_results.append((tool_result, tool_msg))
                continue

            final_results.append(result)

        # Propagate the first force_finish signal in tool-call order.
        for i, tool_ctx in enumerate(tool_contexts):
            ff = tool_ctx.consume_force_finish()
            if ff is not None:
                force_finish_requests[i] = ff.result
        if force_finish_requests:
            ctx.request_force_finish(
                force_finish_requests[min(force_finish_requests)]
            )

        return final_results

    async def _discard_illegal_tool_call(
            self,
            tool_ctx: AgentCallbackContext,
            tool_call: ToolCall,
            illegal_reason: str,
    ) -> Tuple[Any, ToolMessage]:
        """Return an error result without entering BEFORE_TOOL_CALL rails."""
        from openjiuwen.harness.tools import ToolOutput

        error_msg = (
            f"[illegal_tool_call] discarded before execution: "
            f"reason={illegal_reason} name={getattr(tool_call, 'name', '')!r} "
            f"tool_call_id={getattr(tool_call, 'id', '')!r}"
        )
        logger.warning(error_msg)
        tool_result = ToolOutput(success=False, error=error_msg)
        tool_message = ToolMessage(
            content=error_msg,
            tool_call_id=getattr(tool_call, "id", "") or "",
            metadata={"is_error": True, "illegal_tool_call": illegal_reason},
        )
        if isinstance(tool_ctx.inputs, ToolCallInputs):
            tool_ctx.inputs.tool_result = tool_result
            tool_ctx.inputs.tool_msg = tool_message
        return tool_result, tool_message

    @staticmethod
    async def _check_tool_call(
        ctx: AgentCallbackContext,
        tool_call: ToolCall,
    ) -> str | None:
        """Apply extension admission before host tool rails run.

        Only explicitly owned host permission rejections go through host rails.
        Extension and legacy denials still terminate here, without replaying the event.
        """
        from openjiuwen.core.events import Event
        from openjiuwen.core.events.builtins.event_types.tool_check import (
            TOOL_CHECK,
            ToolCheckInput,
            ToolCheckOutput,
            ToolCheckTriggerContext,
        )
        from openjiuwen.core.runner import Runner
        from openjiuwen.core.session.interaction.interactive_input import InteractiveInput
        from openjiuwen.core.single_agent.interrupt.response import InterruptRequest
        from openjiuwen.core.single_agent.interrupt.state import (
            APPROVAL_OWNER,
            RESUME_PERMISSION_CALL_IDS,
            RESUME_BATCH_ALLOW_KEYS,
            RESUME_USER_INPUT_KEY,
        )
        from openjiuwen.harness.rails.interrupt.confirm_rail import ConfirmPayload
        from openjiuwen.harness.rails.security.tool_security_rail import PermissionInterruptRail

        extra = ctx.extra if isinstance(ctx.extra, dict) else {}
        raw_input = extra.get(RESUME_USER_INPUT_KEY)
        if raw_input is not None:
            value: Any = raw_input
            if isinstance(raw_input, InteractiveInput):
                user_inputs = getattr(raw_input, "user_inputs", None) or {}
                value = user_inputs.get(tool_call.id) if isinstance(user_inputs, dict) else None
            elif isinstance(raw_input, dict):
                value = raw_input.get(tool_call.id, raw_input)
            if value is not None:
                payload = PermissionInterruptRail.parse_confirm_payload(value)
                if payload is not None:
                    if payload.approved:
                        return None
                    if tool_call.id in extra.get(RESUME_PERMISSION_CALL_IDS, ()):
                        # Let the owning rail process the original answer. Keep a
                        # per-call veto even if the rail was removed during resume.
                        ctx.mark_tool_skipped("permission.resume")
                        if isinstance(ctx.inputs, ToolCallInputs):
                            ctx.inputs.tool_result = (
                                payload.feedback or "[PERMISSION_REJECTED] User rejected the request."
                            )
                        return None
                    return f"[PERMISSION_DENIED] {payload.feedback or 'User rejected the request.'}"
            return None
        if extra.get(RESUME_BATCH_ALLOW_KEYS) is not None:
            return None

        bus = Runner.get_extension_bus()
        if bus is None:
            return None

        async def invoke_original(
            _ctx: AgentCallbackContext,
        ) -> tuple[None, ToolCheckOutput]:
            return None, ToolCheckOutput(decision="allow")

        output = await bus.trigger(
            Event(
                TOOL_CHECK,
                ToolCheckInput(
                    tool_call_id=tool_call.id,
                    tool_name=tool_call.name,
                    agent_id=getattr(getattr(ctx.agent, "card", None), "id", None),
                ),
            ),
            ctx.session,
            trigger_context=ToolCheckTriggerContext(
                callback_ctx=ctx,
                invoke_original=invoke_original,
            ),
        )
        if not isinstance(output, ToolCheckOutput):
            return None
        if output.decision == "deny":
            return f"[PERMISSION_DENIED] {output.reason or 'Operation not allowed'}"
        if output.decision == "ask":
            raise ToolInterruptException(
                request=InterruptRequest(
                    message=output.reason or f"Approve tool call: {tool_call.name}?",
                    payload_schema=ConfirmPayload.to_schema(),
                    metadata={APPROVAL_OWNER: "extension.tool_check"},
                ),
                tool_call=tool_call,
            )
        return None

    @staticmethod
    async def _answer_denied_tool_call(
        ctx: AgentCallbackContext,
        tool_call: ToolCall,
        denied: str,
    ) -> Tuple[Any, ToolMessage]:
        """Answer an extension admission denial with the normal veto bookkeeping."""
        ctx.mark_tool_skipped("extension.tool_check")
        if isinstance(ctx.inputs, ToolCallInputs):
            ctx.inputs.tool_result = denied
            ctx.inputs.tool_msg = ToolMessage(
                content=denied,
                tool_call_id=getattr(tool_call, "id", "") or "",
                metadata={"is_error": True},
            )
        ctx.consume_tool_skip()
        result, message = AbilityManager._answer_skipped_tool_call(ctx, tool_call)
        try:
            from openjiuwen.core.runner import Runner
            from openjiuwen.core.runner.callback.events import ToolCallEvents

            await Runner.callback_framework.trigger(
                ToolCallEvents.TOOL_CALL_ERROR,
                tool_name=getattr(tool_call, "name", ""),
                tool_id=getattr(tool_call, "id", ""),
                error=denied,
            )
        except Exception as exc:  # pragma: no cover - observability is optional
            logger.warning(f"Failed to trigger TOOL_CALL_ERROR event: {exc}")
        return result, message

    async def _execute_single_with_batch_slot(
            self,
            ctx: AgentCallbackContext,
            tool_call: ToolCall,
            session: Session,
            tag=None,
    ) -> Tuple[Any, ToolMessage]:
        """Run one railed tool call under the optional batch concurrency controller.

        This is the stable-branch equivalent of enterprise ``execute_single``'s
        ``run_with_slot`` wiring: limits apply only inside ``tool_batch_scope``.
        """

        denied = await self._check_tool_call(ctx, tool_call)
        if denied is not None:
            return await self._answer_denied_tool_call(ctx, tool_call, denied)

        async def _run_railed() -> Tuple[Any, ToolMessage]:
            return await self._railed_execute_single_tool_call(
                ctx=ctx,
                tool_call=tool_call,
                session=session,
                tag=tag,
            )

        controller = AbilityManager._tool_batch_concurrency
        if controller is not None:
            return await controller.run_with_slot(tool_call, _run_railed)
        return await _run_railed()

    @staticmethod
    def _skipped_reason_text(result: Any) -> str:
        """Reduce a vetoed call's ``tool_result`` to model-readable text.

        Rails emit either a plain string or the unified error schema dict
        (``status`` / ``error_code`` / ``error_message`` / ``display``). A dict
        repr is noise for the model, so read the human-facing fields first and
        fall back to the string form only for unstructured values.
        """
        if result is None:
            return ""
        if isinstance(result, str):
            return result.strip()
        if isinstance(result, dict):
            for key in ("display", "error_message", "error", "message"):
                value = result.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
            return ""
        return str(result).strip()

    @staticmethod
    def _answer_skipped_tool_call(
        ctx: AgentCallbackContext, tool_call: ToolCall
    ) -> Tuple[Any, ToolMessage]:
        """Answer a vetoed call, guaranteeing a non-empty, attributable result.

        A rail vetoes a call by marking its context and storing the rejection
        reason in ``inputs.tool_result`` and/or ``inputs.tool_msg``. A skipped
        call and a call that ran but produced no output are indistinguishable
        on the model side, so a missing reason reads as an empty turn and
        invites the model to retry the same call blindly.

        Every vetoed call must also carry a ``ToolMessage``: the caller commits
        one per call, and a tool call left without a reply breaks the next
        request's message pairing (a ``tool_calls`` entry with no matching tool
        result). This helper therefore guarantees both halves -- a readable
        reason and a message -- and logs the veto source so the model and the
        operator can tell what happened.

        A rail-supplied reason is preserved unchanged (downstream code and the
        wire schema may rely on its exact shape). Both fields are written back
        to the context as well as returned: callers aggregate by preferring the
        context's ``tool_msg`` when it is not ``None``, so returning a
        placeholder while leaving an empty context message would let the latter
        shadow it.
        """
        source = ""
        try:
            source = ctx.consume_tool_skip_source()
        except AttributeError:  # pragma: no cover - duck-typed contexts
            source = ""

        tool_name = ""
        tool_call_id = ""
        if isinstance(ctx.inputs, ToolCallInputs):
            tool_name = str(ctx.inputs.tool_name or "")
            call = ctx.inputs.tool_call or tool_call
            tool_call_id = str(getattr(call, "id", "") or "")
        if not tool_name:
            tool_name = str(getattr(tool_call, "name", "") or "")
        if not tool_call_id:
            tool_call_id = str(getattr(tool_call, "id", "") or "")

        logger.warning(
            "[ToolSkip] call vetoed tool=%s id=%s source=%s",
            tool_name,
            tool_call_id,
            source or "unknown",
        )

        result = ctx.inputs.tool_result
        tool_msg = ctx.inputs.tool_msg

        # A call may only take the early return when the rail left a usable
        # message. ``tool_result`` alone is not enough: the executor would hand
        # callers (reason, None), the caller prefers the context's ``tool_msg``
        # when not None but gets None, and ReAct then commits no tool message
        # for a call the assistant already announced -- breaking the request's
        # tool_call/tool pairing.
        message_text = ""
        if tool_msg is not None:
            message_text = str(getattr(tool_msg, "content", "") or "")
        if message_text.strip():
            return result, tool_msg  # rail already explained the veto

        # Build the reply text: reuse whatever reason the rail put in
        # ``tool_result`` so its exact wording survives. Structured results
        # (the unified schema dict rails emit) are reduced to their display
        # text -- a dict repr would be noise for the model.
        reason = AbilityManager._skipped_reason_text(result)
        if not reason:
            if source:
                reason = (
                    f"{TOOL_SKIPPED_PREFIX} 本次工具调用被安全策略跳过，"
                    f"未执行工具本体。（来源：{source}）"
                )
            else:
                reason = (
                    f"{TOOL_SKIPPED_PREFIX} 本次工具调用被安全策略跳过，"
                    "未执行工具本体。"
                )
        logger.warning(
            "[ToolSkip] veto without message tool=%s id=%s source=%s "
            "result_has_text=%s; substituting message",
            tool_name,
            tool_call_id,
            source or "unknown",
            bool(reason),
        )
        placeholder = ToolMessage(content=reason, tool_call_id=tool_call_id)
        if isinstance(ctx.inputs, ToolCallInputs):
            # Write both fields: result aggregation prefers this context's
            # ``tool_msg`` when it is not None, and AFTER_TOOL_CALL rails read
            # the context -- it must not disagree with what is returned.
            ctx.inputs.tool_result = reason
            ctx.inputs.tool_msg = placeholder
        return reason, placeholder

    @rail(
        before=AgentCallbackEvent.BEFORE_TOOL_CALL,
        after=AgentCallbackEvent.AFTER_TOOL_CALL,
        on_exception=AgentCallbackEvent.ON_TOOL_EXCEPTION,
    )
    async def _railed_execute_single_tool_call(
            self,
            ctx: AgentCallbackContext,
            tool_call: ToolCall,
            session: Session,
            tag=None,
    ) -> Tuple[Any, ToolMessage]:
        """Execute one tool call under rail lifecycle events."""
        # A veto normally travels on this call's own context
        # (``ctx.mark_tool_skipped()``), so a sibling call can neither observe
        # nor consume it. The legacy ``extra["_skip_tool"]`` key is still
        # honoured for out-of-tree rails and popped here so one call leaves no
        # residue behind -- but that key lives in the invoke-shared dict, so in
        # a concurrent batch a sibling may still consume it first and re-open
        # the #2413 swap. The legacy path is best-effort only; rails outside
        # this repo must migrate to ``mark_tool_skipped(ctx)``.
        legacy_skip = ctx.extra.pop("_skip_tool", None)
        skip_result = ctx.consume_tool_skip() or legacy_skip

        if skip_result:
            # A skipped call must never look like "the tool ran and produced
            # nothing". A veto that left no message reaches the model as an
            # empty turn and the UI as a blank tool result, which is
            # indistinguishable from a real no-output run and invites the model
            # to retry the same call. Always leave a readable reason behind.
            return AbilityManager._answer_skipped_tool_call(ctx, tool_call)

        # Rails may leave a mutable dict on ``tool_args`` (including
        # non-JSON side channels such as debate meta objects). The ToolCall
        # object is shared with session history / checkpoint, so
        # ``arguments`` must stay a JSON string. Keep the runtime dict on
        # ``inputs.tool_args`` and pass it into execute as an override.
        runtime_tool_args: Any = None
        if isinstance(ctx.inputs, ToolCallInputs):
            if ctx.inputs.tool_name:
                tool_call.name = ctx.inputs.tool_name
            if ctx.inputs.tool_args is not None:
                # Rails / interrupt resume may hand back a parsed dict (incl.
                # non-JSON carriers such as InteractiveInput) or a bare
                # InteractiveInput for workflow resume. Persist only a
                # JSON-safe string on the shared ToolCall; keep the runtime
                # value for execute via preparsed_tool_args.
                runtime_tool_args = ctx.inputs.tool_args
                if isinstance(runtime_tool_args, dict):
                    tool_call.arguments = serialize_tool_call_arguments(runtime_tool_args)
                elif isinstance(runtime_tool_args, str):
                    tool_call.arguments = runtime_tool_args
                # else: leave existing str arguments for history; carrier
                # travels only through preparsed_tool_args.

        from openjiuwen.core.common.security.outbound import (
            OUTBOUND_PERMISSION_KEY,
            bind_outbound_permission_key,
        )

        # This scope encloses execution itself: after-tool callbacks are skipped
        # on cancellation/retry, so they cannot own ContextVar cleanup.
        with bind_outbound_permission_key(ctx.extra.get(OUTBOUND_PERMISSION_KEY)):
            emit_timing(
                "tool_execute_start", ctx=ctx, tool_name=tool_call.name, tool_call_id=tool_call.id,
                retry_attempt=ctx.retry_attempt,
            )
            result, tool_msg = await self._execute_single_tool_call(
                tool_call=tool_call,
                session=session,
                tag=tag,
                preparsed_tool_args=(
                    runtime_tool_args
                    if runtime_tool_args is not None
                    and not isinstance(runtime_tool_args, str)
                    else None
                ),
            )
            emit_timing(
                "tool_execute_end", ctx=ctx, tool_name=tool_call.name, tool_call_id=tool_call.id,
                retry_attempt=ctx.retry_attempt,
            )

        if isinstance(ctx.inputs, ToolCallInputs):
            ctx.inputs.tool_call = tool_call
            ctx.inputs.tool_name = tool_call.name
            if runtime_tool_args is not None and not isinstance(runtime_tool_args, str):
                ctx.inputs.tool_args = runtime_tool_args
            else:
                ctx.inputs.tool_args = tool_call.arguments
            ctx.inputs.tool_result = result
            ctx.inputs.tool_msg = tool_msg

        return result, tool_msg

    async def _run_workflow(
            self,
            workflow: Any,
            workflow_id: str,
            tool_args: Any,
            session: Session,
            tool_call: ToolCall,
    ) -> Tuple[Any, Optional[ToolMessage]]:
        """Run a workflow and return (result, tool_message).

        Returns (WorkflowOutput, None) when INPUT_REQUIRED (interruption).
        Returns (result, ToolMessage) on successful completion.
        Raises AbilityExecutionError on failure (caller wraps in try/except).
        """
        from openjiuwen.core.runner import Runner
        from openjiuwen.core.workflow import WorkflowOutput, WorkflowExecutionState

        workflow_session = session.create_workflow_session() if session is not None else None
        workflow_context = (
            await self._context_engine.create_context(context_id=workflow_id, session=session)
            if self._context_engine is not None
            else None
        )
        workflow_output = await Runner.run_workflow(
            workflow,
            inputs=tool_args,
            session=workflow_session,
            context=workflow_context,
        )
        if (
            isinstance(workflow_output, WorkflowOutput)
            and workflow_output.state == WorkflowExecutionState.INPUT_REQUIRED
        ):
            return workflow_output, None

        result = workflow_output.result if isinstance(workflow_output, WorkflowOutput) else workflow_output
        return result, ToolMessage(
            content=_clip_tool_message_text(str(result)),
            tool_call_id=tool_call.id,
        )

    async def _execute_single_tool_call(
            self,
            tool_call: ToolCall,
            session: Session,
            tag=None,
            preparsed_tool_args: Any = None,
    ) -> Tuple[Any, ToolMessage]:
        tool_name = tool_call.name

        mcp_tool_scope = self._resolve_mcp_tool_scope(tool_name)
        if mcp_tool_scope is not None:
            mcp_server_id, underlying_tool_name = mcp_tool_scope
            allowed_tool_names = self._mcp_tool_allowlists.get(mcp_server_id)
            if allowed_tool_names is not None and underlying_tool_name not in allowed_tool_names:
                raise self._build_execution_error(
                    tool_call,
                    f"MCP tool '{underlying_tool_name}' is not allowed for server '{mcp_server_id}'",
                )

        # Prefer rail-provided runtime args (dict with side channels, or a
        # bare InteractiveInput for workflow resume). These are intentionally
        # omitted / not stringified into the persisted ToolCall.arguments.
        if preparsed_tool_args is not None:
            tool_args = preparsed_tool_args
        else:
            try:
                tool_args, repaired_arguments = self._parse_tool_arguments_with_repair(
                    tool_call.arguments
                )
                if repaired_arguments is not None:
                    tool_call.arguments = repaired_arguments
            except ValueError as exc:
                logger.error(f"Tool '{tool_name}' got malformed arguments: {exc}")
                raise self._build_execution_error(tool_call, str(exc)) from exc

        # Check ability type and execute accordingly
        if tool_name in self._tools:
            # Execute Tool - get instance from Runner.resource_mgr
            tool_card = self._tools[tool_name]
            tool_id = tool_card.id or tool_card.name
            from openjiuwen.core.runner import Runner
            tool = Runner.resource_mgr.get_tool(tool_id=tool_id, tag=tag, session=session)
            if not tool:
                raise self._build_execution_error(
                    tool_call,
                    f"Tool instance not found in resource_mgr: {tool_id}",
                )
            # Derive the outer deadline from the arguments when the tool
            # declares its own timeout (bash timeout=600 must survive past the
            # 300s default); a card-level ``resilience.timeout_s`` still wins.
            call_timeout = self._resolve_call_timeout_for_args(tool_card, tool_args)
            # Global hard limit: even exempt tools (None) get a ceiling so they
            # cannot hang the round indefinitely.
            budget_is_hard_limit = call_timeout is None
            if call_timeout is None:
                call_timeout = MAX_TOOL_CALL_TIMEOUT_HARD_LIMIT
            try:
                invoke_kwargs = self._build_tool_invoke_kwargs(
                    tool, call_timeout, budget_is_hard_limit=budget_is_hard_limit
                )
                with anyio.fail_after(
                    self._resolve_outer_timeout(tool, call_timeout, budget_is_hard_limit=budget_is_hard_limit)
                ):
                    result = await invoke_with_context(
                        tool, tool_args, session=session,
                        tool_call_id=tool_call.id, tool_name=tool_name, **invoke_kwargs,
                    )
            except TimeoutError as e:
                error_msg = self._describe_timeout_layer(tool_name, call_timeout, tool_args)
                logger.warning(error_msg)
                raise self._build_execution_error(
                    tool_call,
                    error_msg,
                ) from e
            except asyncio.CancelledError:
                # Do not swallow cancellation; let outer scopes (e.g. DeepAgent
                # round cancellation) propagate correctly through anyio CancelScope.
                logger.warning("[AbilityManager] Task cancellation caught, re-raising CancelledError")
                raise
            except Exception as e:
                client_timeout = self._wrapped_timeout_cause(tool, e)
                if client_timeout is None:
                    error_msg = f"Tool execution error: {e}"
                else:
                    error_msg = self._timeout_error_message(
                        tool_name, invoke_kwargs.get("timeout", call_timeout), client_timeout
                    )
                logger.error(error_msg)
                raise self._build_execution_error(
                    tool_call,
                    error_msg,
                ) from e
        elif tool_name in self._workflows:
            workflow_card = self._workflows[tool_name]
            workflow_id = workflow_card.id or workflow_card.name
            from openjiuwen.core.runner import Runner
            workflow = await Runner.resource_mgr.get_workflow(workflow_id=workflow_id, tag=tag, session=session)
            if not workflow:
                raise self._build_execution_error(
                    tool_call,
                    f"Workflow instance not found in resource_mgr: {workflow_id}"
                )
            try:
                return await self._run_workflow(workflow, workflow_id, tool_args, session, tool_call)
            except Exception as e:
                error_msg = f"Workflow execution error: {str(e)}"
                logger.error(error_msg)
                raise self._build_execution_error(tool_call, error_msg) from e
        elif tool_name in self._agents:
            # Execute sub-Agent - get instance from Runner.resource_mgr
            agent_card = self._agents[tool_name]
            agent_id = agent_card.id or agent_card.name
            from openjiuwen.core.runner import Runner
            agent = await Runner.resource_mgr.get_agent(agent_id=agent_id, session=session)
            if not agent:
                raise self._build_execution_error(
                    tool_call,
                    f"Agent instance not found in resource_mgr: {agent_id}"
                )
            try:
                child_session_id = f"{session.get_session_id()}:{tool_call.id}"
                tool_args["conversation_id"] = child_session_id

                stream_writer_manager = self._get_stream_writer_manager(session)
                child_session_kwargs = kv_cache_hooks.build_child_session_kwargs(
                    agent,
                    session,
                )
                if stream_writer_manager is not None:
                    child_session_kwargs.update({
                        "stream_writer_manager": stream_writer_manager,
                        "close_stream_on_post_run": False,
                        "source_metadata": {"source_agent_id": agent.card.id},
                    })

                child_session = create_agent_session(
                    session_id=child_session_id,
                    card=agent.card,
                    **child_session_kwargs,
                )

                auto_confirm_config = session.get_state(INTERRUPT_AUTO_CONFIRM_KEY)
                if auto_confirm_config:
                    child_session.update_state({INTERRUPT_AUTO_CONFIRM_KEY: auto_confirm_config})

                result = await Runner.run_agent(agent=agent, inputs=tool_args, session=child_session)
            except Exception as e:
                error_msg = f"Agent execution error: {str(e)}"
                logger.error(error_msg)
                raise self._build_execution_error(
                    tool_call,
                    error_msg,
                ) from e
        elif tool_name in self._mcp_servers:
            # Execute MCP tool
            raise self._build_execution_error(
                tool_call,
                f"MCP tool execution not yet implemented: {tool_name}",
            )
        else:
            # Fallback: try to get tool from Runner.resource_mgr by name
            from openjiuwen.core.runner import Runner
            tool = Runner.resource_mgr.get_tool(tool_id=tool_name, tag=tag, session=session)
            if not tool:
                raise self._build_execution_error(
                    tool_call,
                    f"Ability not found in resource_mgr: {tool_name}.{_UNKNOWN_TOOL_NAME_HINT}",
                )
            # Resolve timeout from the tool's own card so non-idempotent
            # tools are exempt on this path too (Layer 0 reads
            # ``ToolCard.idempotent``); the name kwarg is no longer used.
            # Arguments-declared timeouts raise the outer deadline here as well.
            call_timeout = self._resolve_call_timeout_for_args(tool.card, tool_args)
            # Global hard limit: even exempt tools (None) get a ceiling.
            budget_is_hard_limit = call_timeout is None
            if call_timeout is None:
                call_timeout = MAX_TOOL_CALL_TIMEOUT_HARD_LIMIT
            try:
                invoke_kwargs = self._build_tool_invoke_kwargs(
                    tool, call_timeout, budget_is_hard_limit=budget_is_hard_limit
                )
                with anyio.fail_after(
                    self._resolve_outer_timeout(tool, call_timeout, budget_is_hard_limit=budget_is_hard_limit)
                ):
                    result = await invoke_with_context(
                        tool, tool_args, session=session,
                        tool_call_id=tool_call.id, tool_name=tool_name, **invoke_kwargs,
                    )
            except TimeoutError as e:
                error_msg = self._describe_timeout_layer(tool_name, call_timeout, tool_args)
                logger.warning(error_msg)
                raise self._build_execution_error(
                    tool_call,
                    error_msg,
                ) from e
            except asyncio.CancelledError:
                # Do not swallow cancellation; let outer scopes propagate correctly.
                logger.warning("[AbilityManager] Task cancellation caught, re-raising CancelledError")
                raise
            except Exception as e:
                client_timeout = self._wrapped_timeout_cause(tool, e)
                if client_timeout is None:
                    error_msg = f"Tool execution error: {e}"
                else:
                    error_msg = self._timeout_error_message(
                        tool_name, invoke_kwargs.get("timeout", call_timeout), client_timeout
                    )
                logger.error(error_msg)
                raise self._build_execution_error(
                    tool_call,
                    error_msg,
                ) from e

        # Build ToolMessage for successful execution.
        content = self._build_tool_message_content(result)
        tool_message = ToolMessage(
            content=content,
            tool_call_id=tool_call.id
        )

        return result, tool_message

    def _is_tool_in_mcp_server(self, id_in_tool_card):
        mcp_server_id = [mcp_server.server_id for _, mcp_server in self._mcp_servers.items()]
        return any([id_in_tool_card.startswith(f"{mid}.") for mid in mcp_server_id])

    def _resolve_mcp_tool_scope(self, tool_name: str) -> Optional[Tuple[str, str]]:
        """Return ``(server_id, underlying_name)`` for an MCP tool call."""
        tool_card = self._tools.get(tool_name)
        if tool_card is not None:
            tool_id = str(tool_card.id or "")
            for server_name, mcp_server in self._mcp_servers.items():
                id_prefix = f"{mcp_server.server_id}.{server_name}."
                if tool_id.startswith(id_prefix):
                    return mcp_server.server_id, tool_id.removeprefix(id_prefix)

        servers_by_prefix_length = sorted(
            self._mcp_servers.items(),
            key=lambda item: len(item[0]),
            reverse=True,
        )
        for server_name, mcp_server in servers_by_prefix_length:
            resource_prefix = f"{mcp_server.server_id}.{server_name}."
            if tool_name.startswith(resource_prefix):
                return mcp_server.server_id, tool_name.removeprefix(resource_prefix)
            model_prefix = f"mcp_{server_name}_"
            if tool_name.startswith(model_prefix):
                return mcp_server.server_id, tool_name.removeprefix(model_prefix)
        return None
