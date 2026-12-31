# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""AbilityManager Class Definition
"""
from __future__ import annotations

import asyncio
import inspect
import json
import os
import traceback
from collections.abc import Awaitable
from dataclasses import dataclass, field
from typing import List, Any, Union, Optional, Tuple, Dict, Iterable, Callable, Set

import anyio
import jsonschema
from pydantic import BaseModel

from openjiuwen.core.sys_operation.execution_environment import ExecutionEnvironment
from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import AgentError
from openjiuwen.core.common.logging import logger
from openjiuwen.core.common.utils.schema_utils import SchemaUtils
from openjiuwen.core.foundation.llm import ToolMessage, ToolCall
from openjiuwen.core.foundation.tool import ToolInfo
from openjiuwen.core.foundation.tool import Tool
from openjiuwen.core.foundation.tool import ToolCard, ToolExposure
from openjiuwen.core.foundation.tool.base import render_tool_output
from openjiuwen.core.single_agent.tool_registry import ToolRegistry
from openjiuwen.core.single_agent.tool_runtime import (
    BackgroundLaunch, ToolExecutionContext, ToolRuntime, background_request_value,
)
from openjiuwen.core.foundation.tool.schema import ToolOutput
from openjiuwen.core.foundation.llm.utils.request_sanitizer import EMPTY_TOOL_RESULT_TEXT
from openjiuwen.core.foundation.tool.timeout import DEFAULT_TOOL_CALL_TIMEOUT, ToolCallTimeouts
from openjiuwen.core.foundation.tool.client import (
    ClientTool,
    ClientToolContext,
    ClientToolResult,
    ClientToolStatus,
    ClientToolUnavailable,
    as_client_tool_output,
    client_tool_unavailable_output,
    default_client_output,
    is_client_tool,
)
from openjiuwen.core.foundation.tool import McpServerConfig
from openjiuwen.core.foundation.tool.mcp.base import (
    McpToolCard,
    McpToolResult,
    mcp_model_tool_name,
    mcp_model_tool_prefix,
)
from openjiuwen.core.session.agent import Session
from openjiuwen.core.single_agent.rail.base import (
    AgentCallbackContext,
    AgentCallbackEvent,
    ModelCallInputs,
    ToolCallInputs,
    bind_usage_delegation,
    build_usage_delegation_attribution,
    current_usage_invocation_id,
    reset_usage_delegation,
    rail,
)
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.core.workflow import WorkflowCard
from openjiuwen.core.single_agent.interrupt.exception import ToolInterruptException
from openjiuwen.core.single_agent.interrupt.response import (
    CLIENT_TOOL_INTERRUPT_OWNER,
    ClientToolRequest,
    InterruptKind,
    InterruptRequest,
)
from openjiuwen.core.session.agent import create_agent_session
from openjiuwen.core.single_agent.interrupt.state import (
    INTERRUPT_AUTO_CONFIRM_KEY,
    RESUME_INTERRUPT_ANSWERS_KEY,
    InterruptAnswer,
)
from openjiuwen.core.single_agent.kv_cache import kv_cache_child_session

# Ability type definition
Ability = Union[ToolCard, WorkflowCard, AgentCard, McpServerConfig]

# Tag namespace for ability-owned tool domain sweeps. Must stay distinct from
# the card.id tag domain: DeepAgent MCP registration tags the MCP server and
# every one of its tools with ``self.card.id``, and the default ability owner
# id is also ``card.id``, so a bare owner tag in teardown_tools would sweep
# shared/cross-cycle MCP tools out of the registry (dev-review CR-001).
_ABILITY_OWNER_TAG_PREFIX = "ability-owner:"
_MODEL_VISIBLE_TOOL_NAMES_KEY = "_model_visible_tool_names"
_TOOL_CHECK_INTERRUPT_OWNER = "openjiuwen.tool_check"


def _ability_owner_tag(owner_id: str) -> str:
    """Build the namespaced tag isolating ability-owner sweeps from card.id."""
    return f"{_ABILITY_OWNER_TAG_PREFIX}{owner_id}"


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


def _unprocessed_tool_note(tool_call: ToolCall, raised: bool) -> ToolMessage:
    """Stands for a result whose processing did not finish; its content stays out of the context."""
    name = getattr(tool_call, "name", "") or ""
    if raised:
        content = (
            f"[Error not included] Tool '{name}' raised an exception, but processing of the error did not "
            "finish; the error content is not included in the context. Verify the actual effect."
        )
    else:
        content = (
            f"[Result not included] Tool '{name}' returned, but processing of its result did not finish; "
            "the content is not included in the context. Verify the actual effect."
        )
    return ToolMessage(content=content, tool_call_id=tool_call.id)


@dataclass
class _ObservedToolCallContext(AgentCallbackContext):
    """A tool call's context that remembers the rail chains which failed.

    Used only while results are reported (``on_tool_result``). On an error path the ``@rail``
    wrapper only logs a failing ON_TOOL_EXCEPTION / AFTER_TOOL_CALL chain and re-raises the
    tool's error, so that error looks processed although its processing did not finish.
    """

    failed_events: Set[AgentCallbackEvent] = field(default_factory=set, init=False, repr=False)

    async def fire(self, event: AgentCallbackEvent) -> None:
        """Fire as usual and remember the event when its chain raises."""
        try:
            await super().fire(event)
        except Exception:
            self.failed_events.add(event)
            raise


class _ToolResultTracker:
    """Result state of each call in one batch, reported through ``on_tool_result``.

    Every reported message may enter the context: ``None`` while an attempt runs, a note
    once the tool returned or raised but rails have not finished, and the final message
    once they have. Content that has not been fully processed is never reported.
    """

    def __init__(self, on_tool_result: Callable[[ToolCall, Optional[ToolMessage]], None]):
        self._report = on_tool_result
        self._states: Dict[str, str] = {}
        self._messages: Dict[str, ToolMessage] = {}
        self._errors: Dict[str, Exception] = {}

    def started(self, tool_call: ToolCall) -> None:
        """An attempt starts: no result yet, and an earlier attempt's outcome is dropped."""
        self._states.pop(tool_call.id, None)
        self._messages.pop(tool_call.id, None)
        self._errors.pop(tool_call.id, None)
        self._report(tool_call, None)

    def returned(self, tool_call: ToolCall) -> None:
        """The tool returned; its result is not processed yet, so only the note may be used."""
        self._mark(tool_call, "returned", _unprocessed_tool_note(tool_call, raised=False))

    def raised(self, tool_call: ToolCall, error: Exception) -> None:
        """The tool raised ``error``; its error is not processed yet, so only the note may be used."""
        self._errors[tool_call.id] = error
        self._mark(tool_call, "raised", _unprocessed_tool_note(tool_call, raised=True))

    def processed(self, tool_call: ToolCall, message: ToolMessage) -> None:
        """Every rail finished; ``message`` is the final one."""
        self._mark(tool_call, "processed", message)

    def state(self, call_id: str) -> Optional[str]:
        """``returned``, ``raised``, ``processed`` or None while an attempt runs."""
        return self._states.get(call_id)

    def error(self, call_id: str) -> Optional[Exception]:
        """The exception the tool itself raised in the current attempt."""
        return self._errors.get(call_id)

    def message(self, call_id: str) -> Optional[ToolMessage]:
        """The latest reported message: the note or the final message."""
        return self._messages.get(call_id)

    def _mark(self, tool_call: ToolCall, state: str, message: ToolMessage) -> None:
        self._states[tool_call.id] = state
        self._messages[tool_call.id] = message
        self._report(tool_call, message)


def resolve_tool_message(
        inputs: ToolCallInputs,
        exception: BaseException | None,
) -> ToolMessage | None:
    """Return the tool-result message the model receives for one tool call.

    AFTER_TOOL_CALL rails run before ``AbilityManager.execute`` assembles its
    results, so this is the single rule they share with it: a finished or
    skipped call carries the message on ``inputs.tool_msg`` (including any
    rewrite by earlier rails); a call that raised carries it on the
    ``AbilityExecutionError``. ``None`` means no message exists at this point.

    Args:
        inputs: The tool call's callback inputs.
        exception: The exception the tool call raised, if any.

    Returns:
        The model-facing tool message, or ``None``.
    """
    if inputs.tool_msg is not None:
        return inputs.tool_msg
    if isinstance(exception, AbilityExecutionError):
        return exception.tool_message
    return None


def resolve_tool_result_text(
        inputs: ToolCallInputs,
        exception: BaseException | None,
) -> str | None:
    """Return the text the model reads for one tool call.

    Stream producers publish it as ``rendered_result`` next to the structured
    tool result, so displays and restored histories show what the model saw
    instead of re-deriving it from the structured value.

    Args:
        inputs: The tool call's callback inputs.
        exception: The exception the tool call raised, if any.

    Returns:
        The model-facing text, or ``None`` when no message exists yet.
    """
    message = resolve_tool_message(inputs, exception)
    if message is None:
        return None
    content = message.content
    return content if isinstance(content, str) else json.dumps(content, ensure_ascii=False, default=str)


# 单次 tool.invoke 的默认调用级超时上限(秒)。作为"工具自身无超时"时的
# 兜底,防止卡死的 tool.invoke 永久阻塞整轮 task_loop。工具可在
# ``ToolCard.call_timeout`` 声明覆盖；声明 ``None`` 时仍受硬上限约束。

#: Fallback ceiling for tools explicitly exempted with call_timeout=None.
#: Explicit positive budgets may exceed it; it is not a cap on configured values.
MAX_TOOL_CALL_TIMEOUT_HARD_LIMIT: float = float(
    os.getenv("MAX_TOOL_CALL_TIMEOUT_HARD_LIMIT", "3600.0")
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

    def __init__(self, owner_id: Optional[str] = None):
        self.execution_environment_resolver: Callable[[], Awaitable[ExecutionEnvironment]] | None = None
        self._tools: Dict[str, ToolCard] = {}
        self._tool_registry = ToolRegistry()
        self._tool_runtime: ToolRuntime | None = None
        self._workflows: Dict[str, WorkflowCard] = {}
        self._agents: Dict[str, AgentCard] = {}
        self._hidden_agent_names: set[str] = set()
        self._mcp_servers: Dict[str, McpServerConfig] = {}
        self._mcp_tool_allowlists: Dict[str, frozenset[str]] = {}
        self._context_engine = None
        # Monotonic registry revision used by startup-built indexes. A rail can
        # compare this value without rebuilding its index on every model call.
        self._registry_revision = 0
        # Progressive disclosure is an agent-level registration policy.  It is
        # deliberately kept here instead of changing ToolCard's global default:
        # a normal (non-progressive) agent must continue to expose new tools
        # directly unless a card explicitly says otherwise.
        self._progressive_tool_enabled = False
        self._direct_tool_names = {"tool_search"}
        # Per-manager resolved exposure for stateless (process-shared) tool cards.
        # A stateless card is a singleton shared across agents that may run under
        # different progressive policies, so its exposure cannot be frozen on the
        # card itself (the first registrant would permanently decide for every
        # later agent). Each manager tracks its own resolution and restores it on
        # ``list()`` so consumers reading ``card.exposure`` see this manager's
        # value rather than whichever agent last mutated the shared card.
        self._stateless_tool_exposures: Dict[str, ToolExposure] = {}
        # Owner agent id used to qualify stateful tool ids on registration so
        # each agent owns an exclusive resource-manager entry.
        self._owner_id: Optional[str] = owner_id
        self._tool_call_timeouts = ToolCallTimeouts()
        self._tool_timeout_cards: Dict[str, ToolCard] = {}

    @property
    def tool_registry(self) -> ToolRegistry:
        """Return this manager's background policy registry."""
        return self._tool_registry

    def attach_tool_runtime(self, runtime: ToolRuntime | None) -> None:
        """Attach a host-managed runtime using this manager's policy registry."""
        if runtime is not None and runtime.registry is not self._tool_registry:
            raise ValueError("ToolRuntime must use this AbilityManager's ToolRegistry")
        self._tool_runtime = runtime

    def set_tool_call_timeouts(self, config: ToolCallTimeouts | dict | None) -> None:
        """Update timeout cards without replacing registered cards or their owners."""
        self._tool_call_timeouts = ToolCallTimeouts.model_validate(config or {})
        self._tool_timeout_cards = {
            name: self._apply_tool_call_timeout(card) for name, card in self._tools.items()
        }

    def get_tool_timeout_card(self, card: ToolCard) -> ToolCard:
        """Return this agent's timeout policy card, separate from registry ownership.

        A configured override uses a private copy; otherwise the declared card
        is returned. Callers imposing runtime limits must use this card so
        their limits apply to execution without replacing the registry card.
        """
        if self._tools.get(card.name) is card:
            return self._tool_timeout_cards.get(card.name, card)
        return self._apply_tool_call_timeout(card)

    @staticmethod
    def resolve_call_timeout(card: Optional[ToolCard]) -> Optional[float]:
        """Read a card's explicit or legacy budget; None requests the fallback ceiling."""
        return AbilityManager._resolve_call_timeout(card)

    def get_tool_call_timeout(self, tool: Any, inputs: Any) -> float:
        """Resolve the configured, input-aware budget before transport cleanup slack."""
        card = self._tools.get(tool.card.name, tool.card)
        card = self.get_tool_timeout_card(card)
        timeout = self._resolve_call_timeout(card)
        budget_is_hard_limit = timeout is None
        return self._resolve_configured_invocation_timeout(
            tool, card, inputs,
            MAX_TOOL_CALL_TIMEOUT_HARD_LIMIT if budget_is_hard_limit else timeout,
            budget_is_hard_limit=budget_is_hard_limit,
        )

    def _apply_tool_call_timeout(self, card: ToolCard) -> ToolCard:
        overrides = self._tool_call_timeouts.tools
        name = card.name
        if isinstance(card, McpToolCard):
            overrides = self._tool_call_timeouts.mcp.get(card.server_name, {})
            name = name.removeprefix(mcp_model_tool_prefix(card.server_name))
        if name not in overrides:
            return card
        return card.model_copy(update={"call_timeout": overrides[name]})

    def _resolve_forwarded_timeout(self, tool, inputs, timeout, *, tag, session):
        """Let progressive forwarding outlive the target's complete outer budget."""
        if not getattr(tool, "accepts_tool_callback_context", False) or tool.card.name != "tool_call":
            return timeout
        if not isinstance(inputs, dict) or inputs.get("name") == "tool_call":
            return timeout
        card = self._tools.get(inputs.get("name"))
        if card is None:
            return timeout
        card = self.get_tool_timeout_card(card)
        from openjiuwen.core.runner import Runner

        target = Runner.resource_mgr.get_tool(tool_id=card.id, tag=tag, session=session)
        if target is None:
            return timeout
        budget = self._resolve_call_timeout(card)
        exempt = budget is None
        budget = MAX_TOOL_CALL_TIMEOUT_HARD_LIMIT if exempt else budget
        budget = self._resolve_configured_invocation_timeout(
            target, card, inputs.get("args", {}), budget, budget_is_hard_limit=exempt,
        )
        return self._resolve_outer_timeout(target, budget, budget_is_hard_limit=exempt) + 10.0

    @property
    def registry_revision(self) -> int:
        """Return the revision of the registered ability-card catalog."""
        return self._registry_revision

    def _mark_registry_changed(self) -> None:
        self._registry_revision += 1

    def set_tool_exposure_policy(
            self,
            progressive_tool_enabled: bool,
            direct_tool_names: Optional[Iterable[str]] = None,
    ) -> None:
        """Set the default exposure policy used by subsequent registrations.

        Explicit ``ToolCard(exposure=...)`` values always win.  Owned
        (non-stateless) cards keep their registration-time resolution: exposure
        is a registration-time decision, so a hot-reconfigure only affects cards
        registered after the new policy is applied. Stateless (process-shared)
        cards are singletons registered across agents that may run under
        different progressive policies, so they are re-resolved under the new
        policy to avoid leaving them pinned to a previous agent's decision.
        """
        self._progressive_tool_enabled = bool(progressive_tool_enabled)
        if direct_tool_names is not None:
            self._direct_tool_names = {
                str(name).strip()
                for name in direct_tool_names
                if str(name).strip()
            }
        # Re-resolve stateless (process-shared) cards under the new policy so a
        # hot-reconfigure does not leave them pinned to the old decision. Owned
        # cards keep their registration-time resolution as before.
        for name, card in list(self._tools.items()):
            if getattr(card, "stateless", False):
                self._stateless_tool_exposures[name] = self._resolve_exposure(card)
                card.exposure = self._stateless_tool_exposures[name]

    def _resolve_exposure(self, card: ToolCard) -> ToolExposure:
        """Resolve a card's exposure under this manager's current policy.

        Explicitly declared exposure (``ToolCard(exposure=...)``) always wins
        and is returned as-is; otherwise the name is checked against the direct
        allowlist, then the progressive toggle decides deferred vs direct.
        """
        name = str(getattr(card, "name", "") or "")
        declared_marker = card.get_exposure_declared()
        if declared_marker is None:
            declared_marker = "exposure" in getattr(card, "model_fields_set", set())
            card.set_exposure_declared(declared_marker)
        if declared_marker:
            return getattr(card, "exposure", ToolExposure.DIRECT)
        if name in self._direct_tool_names:
            return ToolExposure.DIRECT
        return (
            ToolExposure.DEFERRED
            if self._progressive_tool_enabled
            else ToolExposure.DIRECT
        )

    def _restore_stateless_exposure(self, name: str, card: ToolCard) -> ToolCard:
        """Restore this manager's resolved exposure onto a stateless shared card.

        A stateless (process-shared) card is a singleton mutated by every agent
        that registers it. Consumers reading ``card.exposure`` through this
        manager (``get``/``list``) must see this manager's own resolution, not
        whichever agent last wrote the shared field. This is the single restore
        point called by every read path that returns tool cards.
        """
        exposure = self._stateless_tool_exposures.get(name)
        if exposure is not None:
            card.exposure = exposure
        return card

    def _apply_tool_exposure_policy(self, card: ToolCard) -> ToolExposure:
        """Resolve and assign the card's exposure at registration time."""
        name = str(getattr(card, "name", "") or "")
        resolved = self._resolve_exposure(card)
        if getattr(card, "stateless", False):
            # Stateless (process-shared) cards are singletons registered across
            # agents that may run under different progressive policies. Track the
            # resolution per-manager and write it onto the shared card so
            # consumers reading ``card.exposure`` see this manager's value. Do
            # NOT freeze the declared marker: the next manager must be free to
            # resolve under its own policy instead of inheriting this one's.
            self._stateless_tool_exposures[name] = resolved
            card.exposure = resolved
            return resolved
        card.exposure = resolved
        # Treat the resolved value as fixed for this card. This keeps a shared
        # stateless card stable if another agent registers the same instance.
        card.set_exposure_declared(True)
        return resolved

    def set_owner_id(self, owner_id: Optional[str]) -> None:
        """Set the owner agent id used to qualify stateful tool ids."""
        self._owner_id = owner_id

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

    def get_mcp_tool_allowlist(self, server_id: str) -> Optional[frozenset]:
        """Return the allowlist currently in force for one MCP server.

        ``None`` means unrestricted — no policy registered, or one explicitly
        cleared with ``set_mcp_tool_allowlist(..., None)``. The returned
        frozenset may be empty, meaning no tools from the server are
        permitted. Consumers that must preserve a policy across a
        remove/re-add cycle read it here instead of a config field, so an
        explicit clear is never mistaken for a stale declaration.
        """
        server_id = str(server_id or "").strip()
        if not server_id:
            return None
        return self._mcp_tool_allowlists.get(server_id)

    @staticmethod
    def _render_tool_result(tool: Tool, tool_call: ToolCall, result: Any) -> str:
        """Render a tool result through the tool's own ``render_for_llm``.

        The tool has already run, possibly with side effects, so a failing
        custom renderer must not turn a finished call into an execution error
        (and a retry). It is logged and the base rendering is used instead.
        """
        try:
            text = tool.render_for_llm(result)
        except Exception:
            logger.exception(
                "Tool '%s' failed to render its result, falling back to the default rendering",
                tool_call.name,
            )
            text = Tool.render_for_llm(tool, result)
        if isinstance(text, str) and text.strip():
            if result is None and text == "None":
                return EMPTY_TOOL_RESULT_TEXT
            return text
        if isinstance(result, (ToolOutput, McpToolResult)):
            fallback = render_tool_output(result)
            if isinstance(fallback, str) and fallback.strip():
                return fallback
            return "Tool succeeded with empty output." if result.success else "Tool failed without an error message."
        return EMPTY_TOOL_RESULT_TEXT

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
    def _ensure_tool_task(
            cls,
            awaitable: Any,
            *,
            tool_call: Optional[ToolCall] = None,
            on_task_started: Optional[Callable[[asyncio.Task], None]] = None,
    ) -> asyncio.Task:
        """Wrap an awaitable as a Task only when it is about to run.

        Eager ``create_task`` for an entire tool batch would start every call
        immediately and break resource serialization / ``parallel_safe=False``
        barriers. Callers that need abort-time cancel tracking can pass
        ``on_task_started`` to observe each Task when it is first scheduled.
        """
        if isinstance(awaitable, asyncio.Task):
            task = awaitable
        else:
            name = (
                f"tool:{tool_call.name}:{tool_call.id}"
                if tool_call is not None
                else None
            )
            task = (
                asyncio.create_task(awaitable, name=name)
                if name
                else asyncio.create_task(awaitable)
            )
        if on_task_started is not None:
            on_task_started(task)
        return task

    @classmethod
    async def _await_tool_task(
            cls,
            awaitable: Any,
            *,
            tool_call: Optional[ToolCall] = None,
            on_task_started: Optional[Callable[[asyncio.Task], None]] = None,
    ) -> Any:
        """Start (if needed) and await one tool task, mapping exceptions to values."""
        task = cls._ensure_tool_task(
            awaitable,
            tool_call=tool_call,
            on_task_started=on_task_started,
        )
        try:
            return await task
        except BaseException as exc:  # Match gather(return_exceptions=True).
            return exc

    @classmethod
    async def _execute_resource_ordered_tool_tasks(
            cls,
            tool_calls: List[ToolCall],
            tasks: List[Any],
            *,
            on_task_started: Optional[Callable[[asyncio.Task], None]] = None,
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
                # Delay Task creation until this lane is ready for the call so
                # earlier same-resource work actually blocks later starts.
                result = await cls._await_tool_task(
                    tasks[index],
                    tool_call=tool_calls[index],
                    on_task_started=on_task_started,
                )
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
            *,
            on_task_started: Optional[Callable[[asyncio.Task], None]] = None,
    ) -> List[Any]:
        """Run parallel-safe tools concurrently and non-safe tools exclusively.

        Parallel-safe batches still preserve the existing per-resource ordering
        rule, so repeated file operations for one path execute in model-emitted
        order while different resources can overlap. A non-parallel-safe tool
        forms a single-call barrier: earlier safe calls finish before it starts,
        and later calls wait until it completes.

        Awaitables are scheduled as Tasks only when execution is permitted, so
        barrier / resource-order semantics control start time, not merely wait
        order. Optional ``on_task_started`` records each Task for abort cleanup.
        """
        results: List[Any] = [None] * len(tasks)
        batch_call_indices: List[int] = []

        async def _flush_parallel_batch() -> None:
            if not batch_call_indices:
                return
            batch_results = await cls._execute_resource_ordered_tool_tasks(
                [tool_calls[index] for index in batch_call_indices],
                [tasks[index] for index in batch_call_indices],
                on_task_started=on_task_started,
            )
            for index, result in zip(batch_call_indices, batch_results):
                results[index] = result
            batch_call_indices.clear()

        for index, single_tool_call in enumerate(tool_calls):
            if cls._is_parallel_safe_tool_call(single_tool_call, tool_cards):
                batch_call_indices.append(index)
                continue

            await _flush_parallel_batch()
            results[index] = await cls._await_tool_task(
                tasks[index],
                tool_call=single_tool_call,
                on_task_started=on_task_started,
            )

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
        # Zero-argument tool calls from OpenAI-compatible providers commonly
        # arrive as empty/whitespace arguments (or omitted and normalized to "").
        if not arguments.strip():
            return {}, None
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
                content=message,
                tool_call_id=tool_call.id,
            ),
        )

    @staticmethod
    def _resolve_call_timeout(
            tool_card: Optional[ToolCard],
    ) -> Optional[float]:
        """Resolve the card-level fallback budget for ``tool.invoke``.

        Override order:

        1. Explicit ``ToolCard.call_timeout`` (including ``None``).
        2. Legacy ``ToolCard.properties["resilience"]["timeout_s"]`` declared:
           ``None`` or non-positive → ``None`` (exempt, internal timeout governs);
           a positive number → that many seconds.
        3. Neither declared → ``DEFAULT_TOOL_CALL_TIMEOUT``.

        ``ToolCard.idempotent`` is no longer consulted here. Whether a tool
        is retried on failure is owned by ``ToolCallResilienceRail``; the
        card-level timeout applies uniformly. At the call site, an exempt
        (``None``) result falls back to ``MAX_TOOL_CALL_TIMEOUT_HARD_LIMIT``.
        The tool's ``get_call_timeout`` hook then resolves the final budget
        from this fallback and the invocation inputs.
        """
        properties = getattr(tool_card, "properties", None) if tool_card else None
        if tool_card is not None and "call_timeout" in tool_card.model_fields_set:
            return tool_card.call_timeout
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
        try:
            value = float(declared)
        except (TypeError, ValueError):
            return DEFAULT_TOOL_CALL_TIMEOUT
        return value if value > 0 else None

    @staticmethod
    def _resolve_invocation_timeout(
            tool: Any,
            tool_args: Any,
            default_timeout: float,
    ) -> float:
        """Apply the tool's input-aware ``get_call_timeout`` hook to the card budget.

        Resource lookup may return a tracing proxy rather than a ``Tool``
        instance. Resolve the hook by capability so wrapping does not discard
        the tool's budget; absent hooks and non-numeric results keep the card budget.
        """
        get_call_timeout = getattr(tool, "get_call_timeout", None)
        if not callable(get_call_timeout):
            return default_timeout
        timeout = get_call_timeout(tool_args, default_timeout=default_timeout)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            return default_timeout
        return timeout

    @staticmethod
    def _resolve_configured_invocation_timeout(
            tool: Any,
            card: ToolCard,
            inputs: Any,
            default_timeout: float,
            *,
            budget_is_hard_limit: bool,
    ) -> float:
        timeout = AbilityManager._resolve_invocation_timeout(tool, inputs, default_timeout)
        if budget_is_hard_limit:
            return min(timeout, MAX_TOOL_CALL_TIMEOUT_HARD_LIMIT)
        # These two dispatch tools derive their budget from the selected child
        # or wait request. Ordinary tools cannot expand an explicit card limit.
        if "call_timeout" in card.model_fields_set and card.name not in {"task_tool", "subagent_wait"}:
            return min(timeout, card.call_timeout)
        return timeout

    @staticmethod
    def _build_tool_invoke_kwargs(
            tool: Any,
            call_timeout: float,
            session: Session,
            callback_context: Optional[AgentCallbackContext],
    ) -> Dict[str, Any]:
        """Build the shared ``tool.invoke`` kwargs for both execution paths.

        Used by the registered-tool branch and the resource_mgr fallback
        branch of ``_execute_single_tool_call_bound`` so both resolve the
        budget identically (issue #1976): the resolved call timeout is
        forwarded to MCP tools as the per-call ``timeout`` kwarg so the
        client-side wait raises a precise error inside the outer
        ``anyio.fail_after`` ceiling. Non-MCP tools keep their invocation
        contract (no extra kwarg).
        """
        invoke_kwargs: Dict[str, Any] = {"session": session}
        if isinstance(getattr(tool, "card", None), McpToolCard):
            invoke_kwargs["timeout"] = call_timeout
        # The fixed progressive ``tool_call`` wrapper needs the active
        # callback context to dispatch its discovered target through this
        # AbilityManager. Keep the extra kwarg opt-in so ordinary tools and
        # third-party tools retain their existing invocation contract.
        if (
            callback_context is not None
            and getattr(tool, "accepts_tool_callback_context", False)
        ):
            invoke_kwargs["_tool_callback_context"] = callback_context
        return invoke_kwargs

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
        slack is added and the client gets the same budget as the outer scope.
        """
        if budget_is_hard_limit:
            return call_timeout
        if not isinstance(getattr(tool, "card", None), McpToolCard):
            return call_timeout
        slack = call_timeout * MCP_OUTER_TIMEOUT_GRACE_SHARE
        slack = min(max(slack, MCP_OUTER_TIMEOUT_GRACE_MIN_SECONDS), MCP_OUTER_TIMEOUT_GRACE_MAX_SECONDS)
        return call_timeout + slack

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
            timeout: Optional[TimeoutError] = None,
    ) -> str:
        """Build model-facing text identifying timeout as the execution failure.

        The generic text always comes first and names the declared budget, so
        callers that parse ``timed out after Ns`` and the retry rail's
        "timed out" marker keep working. The client's own message, when it
        has one, is appended as the precise cause; a bare ``TimeoutError``
        (streamable-http, SSE) adds nothing rather than an empty fragment.
        """
        message = f"Tool '{tool_name}' execution failed: timed out after {call_timeout}s"
        client_message = str(timeout).strip() if timeout is not None else ""
        if client_message:
            message = f"{message} ({client_message})"
        return f"{message}."

    @staticmethod
    def _get_stream_writer_manager(session: Session) -> Any:
        try:
            return session._inner.stream_writer_manager()  # pylint: disable=protected-access
        except AttributeError:
            return None

    def add(
            self,
            ability: Union[Ability, List[Ability]],
            *,
            expose_agent_cards: bool = True,
    ) -> Union[AddAbilityResult, List[AddAbilityResult]]:
        """Add an ability

        Args:
            ability: Ability Card to add
            expose_agent_cards: Whether newly added AgentCards should be
                included in the model-facing tool list.

        Returns:
            AddAbilityResult for single ability input,
            or List[AddAbilityResult] for list input
        """

        def add_single_ability(_ability: Ability) -> AddAbilityResult:
            if isinstance(_ability, ToolCard):
                old_registered = self._tools.get(_ability.name)
                if old_registered is not None and old_registered.id != _ability.id:
                    logger.warning(
                        f"Duplicate tool ability detected: "
                        f"name='{_ability.name}', "
                        f"existing_id='{old_registered.id}', "
                        f"new_id='{_ability.id}'. "
                        f"Keep existing ability and skip new one."
                    )
                    return AddAbilityResult(
                        name=_ability.name,
                        added=False,
                        reason="duplicate_tool",
                    )
                self._tool_timeout_cards[_ability.name] = self._apply_tool_call_timeout(_ability)
                self._apply_tool_exposure_policy(_ability)
                self._tool_registry.sync_from_card(_ability)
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
                    self._mark_registry_changed()
                    return AddAbilityResult(
                        name=_ability.name,
                        added=True,
                        reason="refreshed_tool",
                    )
                self._tools[_ability.name] = _ability
                self._mark_registry_changed()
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
                self._mark_registry_changed()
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
                if expose_agent_cards:
                    self._hidden_agent_names.discard(_ability.name)
                else:
                    self._hidden_agent_names.add(_ability.name)
                self._mark_registry_changed()
                return AddAbilityResult(
                    name=_ability.name,
                    added=True,
                    reason="added_agent",
                )

            elif isinstance(_ability, McpServerConfig):
                existing = self._mcp_servers.get(_ability.server_name)
                if existing is not None:
                    # Apply the re-declared allowlist to the MOUNTED server.
                    # ``server_id`` defaults to a fresh uuid, so a re-declared
                    # server usually carries a new id: keying the policy by the
                    # incoming id would write it where no mount reads it —
                    # silently dropping the user's declaration (fail-open) and
                    # leaving an orphaned entry. Keying by the mounted id
                    # honors the tightening on every duplicate path (plugin
                    # binding, re-configure, explicit re-add).
                    if _ability.allowed_tools is not None:
                        self.set_mcp_tool_allowlist(existing, _ability.allowed_tools)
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
                # First mount: apply the allowlist before mutating state so an
                # invalid server_id raises with no half-registered state (a
                # retry would otherwise hit the duplicate branch above and
                # skip the allowlist for good).
                if _ability.allowed_tools is not None:
                    self.set_mcp_tool_allowlist(_ability, _ability.allowed_tools)
                self._mcp_servers[_ability.server_name] = _ability
                self._mark_registry_changed()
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
            owner of the same id wins. When ``owner_id`` is set the registration
            is also tagged ``ability-owner:{owner_id}`` so
            :meth:`teardown_tools` can sweep the whole owner domain, including
            session-suffixed ids that never left through exact-id removal.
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
            # Never the bare owner id: that equals card.id by default, which is
            # also the MCP registration tag domain (CR-001).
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

        Exact-id removal covers tools this manager still lists
        (``card.id == f"{name}_{owner_id}"``). A namespaced
        ``ability-owner:{owner_id}`` tag sweep is the backstop for entries
        registered with this owner's tag but not through this manager's
        exact-id form (session-suffixed ids that otherwise never leave the
        process-global registry). Stateless shared singletons and the
        ``card.id`` tag domain used by MCP registration are left in place.
        """
        from openjiuwen.core.runner import Runner

        if not self._owner_id:
            return

        def _warn_remove_failures(result: Any, *, what: str) -> None:
            items = result if isinstance(result, list) else [result]
            for item in items:
                is_err = getattr(item, "is_err", None)
                if not callable(is_err) or not is_err():
                    continue
                detail = getattr(item, "msg", None)
                err = detail() if callable(detail) else item
                logger.warning(
                    "AbilityManager teardown: remove_tool failed for %s: %s",
                    what,
                    err,
                )

        for name, card in list(self._tools.items()):
            if card.stateless or card.id != f"{name}_{self._owner_id}":
                continue
            self.remove(name)
            _warn_remove_failures(
                Runner.resource_mgr.remove_tool(card.id),
                what=card.id,
            )
        owner_tag = _ability_owner_tag(self._owner_id)
        _warn_remove_failures(
            Runner.resource_mgr.remove_tool(
                tag=owner_tag, skip_if_tag_not_exists=True
            ),
            what=f"tag={owner_tag}",
        )

    def _remove_tool_card(self, name: str) -> ToolCard | None:
        card = self._tools.pop(name, None)
        self._tool_timeout_cards.pop(name, None)
        self._stateless_tool_exposures.pop(name, None)
        self._tool_registry.unregister(name)
        return card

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
                removed = self._remove_tool_card(name)
            if name in self._workflows:
                removed = self._workflows.pop(name, None)
            if name in self._agents:
                removed = self._agents.pop(name, None)
                self._hidden_agent_names.discard(name)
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
                        self._remove_tool_card(tool_name)
                    self._mcp_tool_allowlists.pop(server_id, None)
                removed = mcp_server
            if removed is not None:
                self._mark_registry_changed()
            return removed
        elif isinstance(name, list):
            result = []
            for item in name:
                removed = None
                if item in self._tools:
                    removed = self._remove_tool_card(item)
                if item in self._workflows:
                    removed = self._workflows.pop(item, None)
                if item in self._agents:
                    removed = self._agents.pop(item, None)
                    self._hidden_agent_names.discard(item)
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
                            self._remove_tool_card(tool_name)
                        self._mcp_tool_allowlists.pop(server_id, None)
                    removed = mcp_server
                result.append(removed)
            if any(item is not None for item in result):
                self._mark_registry_changed()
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

    def remove_agent_card(self, name: str) -> Optional[AgentCard]:
        """Remove only an AgentCard ability by name.

        Unlike :meth:`remove`, same-named ToolCard, WorkflowCard and MCP server
        abilities are left untouched.  Team coordination code uses this when it
        reconciles a supervisor's sub-agent surface without disturbing other
        abilities that happen to share a name.

        Args:
            name: AgentCard name to remove.

        Returns:
            Removed AgentCard, or None if no AgentCard with that name exists.
        """
        card = self._agents.pop(name, None)
        if card is not None:
            self._hidden_agent_names.discard(name)
            self._mark_registry_changed()
        return card

    def get(self, name: str) -> Optional[Ability]:
        """Get an ability Card by name

        Args:
            name: Ability name

        Returns:
            Ability Card, or None if not found
        """
        if name in self._tools:
            return self._restore_stateless_exposure(name, self._tools[name])
        if name in self._workflows:
            return self._workflows[name]
        if name in self._agents:
            return self._agents[name]
        if name in self._mcp_servers:
            return self._mcp_servers[name]
        return None

    def list(self) -> List[Ability]:
        """List all ability Cards

        Returns:
            List of all ability Cards
        """
        abilities: List[Ability] = []
        # Restore this manager's per-agent resolution onto stateless (process-
        # shared) cards so consumers reading ``card.exposure`` see the value
        # resolved under *this* agent's progressive policy rather than whichever
        # manager last mutated the shared singleton.
        for name in self._stateless_tool_exposures:
            card = self._tools.get(name)
            if card is not None:
                self._restore_stateless_exposure(name, card)
        abilities.extend(self._tools.values())
        abilities.extend(self._workflows.values())
        abilities.extend(self._agents.values())
        abilities.extend(self._mcp_servers.values())
        return abilities

    def registered_mcp_tool_cards(self) -> list[tuple[McpServerConfig, ToolCard]]:
        """Return locally registered MCP tools permitted for this agent, without a server refresh."""
        from openjiuwen.core.runner import Runner

        cards = []
        for server in self._mcp_servers.values():
            if not server.server_id:
                continue
            prefix = f"{server.server_id}.{server.server_name}."
            allowed = self._mcp_tool_allowlists.get(server.server_id)
            for tool_id in Runner.resource_mgr.get_mcp_tool_ids(server.server_id):
                if not tool_id.startswith(prefix):
                    continue
                name = tool_id.removeprefix(prefix)
                if allowed is not None and name not in allowed:
                    continue
                card = self._tools.get(mcp_model_tool_name(server.server_name, name))
                if card is not None and card.id == tool_id:
                    cards.append((server, card))
        return cards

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

        # Convert ToolCards to ToolInfo
        for name, tool_card in self._prioritize_paid_search(list(self._tools.items())):
            if names is None or name in names:
                id_in_tool_card = tool_card.id
                if not self._is_tool_in_mcp_server(id_in_tool_card):
                    tool_info = ToolInfo(
                        name=tool_card.name,
                        description=tool_card.description or "",
                        parameters=tool_card.input_params or {}
                    )
                    tool_infos.append(tool_info)

        # Convert WorkflowCards to ToolInfo
        for name, workflow_card in self._workflows.items():
            if names is None or name in names:
                tool_info = ToolInfo(
                    name=workflow_card.name,
                    description=workflow_card.description or "",
                    parameters=workflow_card.input_params or {}
                )
                tool_infos.append(tool_info)

        # Convert AgentCards to ToolInfo
        for name, agent_card in self._agents.items():
            if name in self._hidden_agent_names:
                continue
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

                tool_info = ToolInfo(
                    name=agent_card.name,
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
                    mcp_tool_name = mcp_model_tool_name(mcp_server_name, underlying_tool_name)
                    mcp_tool_id = f'{mcp_server_id}.{mcp_server_name}.{underlying_tool_name}'
                    mcp_tool.name = mcp_tool_name
                    existing_card = self._tools.get(mcp_tool_name)
                    if existing_card is None or existing_card.id != mcp_tool_id:
                        # MCP tool cards are materialized lazily when the
                        # server's schemas are first fetched. Route this path
                        # through the same registration policy as ordinary
                        # tools so progressive agents mark them deferred and
                        # advance the ordinary registry revision through add().
                        existing_card = McpToolCard(
                            server_name=mcp_server_name,
                            server_id=mcp_server_id,
                            id=mcp_tool_id,
                            name=mcp_tool_name,
                            description=mcp_tool.description,
                            input_params=mcp_tool.parameters or {},
                        )
                        self.add(existing_card)
                    tool_infos.append(mcp_tool)

        return tool_infos

    async def execute(
            self,
            ctx: AgentCallbackContext,
            tool_call: Union[ToolCall, List[ToolCall]],
            session: Session,
            parallel_tool_calls: bool = True,
            tag=None,
            *,
            on_tool_result: Optional[Callable[[ToolCall, Optional[ToolMessage]], None]] = None,
    ) -> List[Tuple[Any, ToolMessage]]:
        """Execute ability call(s) with per-tool rail hooks.

        Get instance from Runner.resource_mgr by card info, execute and return

        Args:
            ctx: Shared callback context for tool-call lifecycle
            tool_call: Single tool call or list of tool calls
            session: Session instance
            on_tool_result: Optional synchronous callback receiving, while the batch runs, the
                message each call would leave in the context: ``None`` when an attempt starts,
                a note as soon as the tool returns or raises (its content is not processed
                yet), and the final message once AFTER_TOOL_CALL / ON_TOOL_EXCEPTION rails
                have finished. Lets a caller keep the facts an abort would otherwise lose.
                With it, a call whose processing was cut off ends the batch with its note,
                never with unprocessed content. Interrupted calls are not reported.

        Returns:
            List of (result, ToolMessage) tuples
        """
        tool_calls = self._normalize_tool_calls(tool_call)
        if not tool_calls:
            return []
        tracker = _ToolResultTracker(on_tool_result) if on_tool_result is not None else None

        # Each tool call gets an isolated callback context to avoid races
        # between concurrent BEFORE/AFTER_TOOL_CALL hooks. Copy ``extra`` so
        # parallel tools do not race on shared dict mutations (e.g. pop).
        tool_contexts: List[AgentCallbackContext] = []
        call_coros = []
        shared_extra = ctx.extra if isinstance(ctx.extra, dict) else {}
        if isinstance(ctx.inputs, ModelCallInputs):
            # Snapshot the model's tool window before switching to ToolCallInputs.
            shared_extra = dict(shared_extra)
            shared_extra[_MODEL_VISIBLE_TOOL_NAMES_KEY] = tuple(sorted({
                tool.name for tool in (ctx.inputs.tools or []) if tool.name
            }))
        context_type = _ObservedToolCallContext if tracker is not None else AgentCallbackContext
        for single_tool_call in tool_calls:
            tool_ctx = context_type(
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
                extra=dict(shared_extra),
            )
            # Propagate steering queue so after_tool_call
            # rails can push_steering() on the same queue.
            if ctx.steering_queue is not None:
                tool_ctx.bind_steering_queue(
                    ctx.steering_queue
                )
            tool_contexts.append(tool_ctx)
            # An answered client call passed its before_tool_call rails when it paused.
            answered_client_call = is_client_tool(self._tools.get(single_tool_call.name)) and (
                self._client_answer(tool_ctx, single_tool_call) is not None
            )
            if answered_client_call:
                call_coro = self._finish_client_tool_call(
                    ctx=tool_ctx, tool_call=single_tool_call, session=session, tag=tag
                )
            else:
                call_coro = self._checked_execute_single_tool_call(
                    ctx=tool_ctx,
                    tool_call=single_tool_call,
                    session=session,
                    tag=tag,
                    tracker=tracker,
                )
            if tracker is not None:
                call_coro = self._report_final_tool_message(call_coro, tool_ctx, single_tool_call, tracker)
            call_coros.append(call_coro)

        results = []
        scheduled_tasks: List[asyncio.Task] = []
        try:
            if parallel_tool_calls:
                # Preserve parallelism across independent resources while executing
                # calls for the same file in model-emitted order. Tools marked as
                # non-parallel-safe execute as exclusive barriers within the turn.
                # Tasks are created lazily when a call is allowed to start so
                # resource / parallel_safe barriers control start time; started
                # Tasks are tracked for abort-time cancel without waiter aliasing.
                results = await self._execute_parallel_tool_tasks(
                    tool_calls,
                    call_coros,
                    tool_cards=self._tools,
                    on_task_started=scheduled_tasks.append,
                )
            else:
                # Execute all tool calls in sequence (do not pre-schedule).
                for coro in call_coros:
                    try:
                        result = await coro
                    except Exception as e:
                        result = e
                    results.append(result)
        finally:
            # Ensure leftover parallel tool tasks are cancelled if the outer
            # gather was interrupted (stall / abort) mid-batch. Shield so a
            # second parent cancel cannot abandon children mid-cleanup.
            for task in scheduled_tasks:
                if not task.done():
                    task.cancel()
            if scheduled_tasks:
                await asyncio.shield(
                    asyncio.gather(*scheduled_tasks, return_exceptions=True)
                )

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
                    tracked = tracker.message(tc.id) if tracker is not None else None
                    if tracked is not None:
                        # The tool had returned or raised before the cancel: keep that fact, not its content.
                        final_results.append((None, tracked))
                        continue
                    error_msg = f"[Interrupted] Tool '{tc.name}' execution was cancelled by user."
                    logger.warning(error_msg)
                    tool_message = ToolMessage(
                        content=error_msg,
                        tool_call_id=tc.id,
                    )
                    final_results.append((None, tool_message))
                    continue

                error_msg = f"Ability execution error: {str(result)}"
                # `result` is a captured exception from gather()/sequential fallback,
                # not the active exception, so logger.exception() would record nothing.
                # Format its own traceback explicitly instead.
                tb = "".join(traceback.format_exception(type(result), result, result.__traceback__))
                logger.error("%s\n%s", error_msg, tb)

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
                        error_message=error_msg,
                    )
                except Exception as e:
                    logger.warning(f"Failed to trigger TOOL_CALL_ERROR event: {e}")

                tool_result = None
                tool_message = None
                if tracker is not None and tracker.state(tool_calls[i].id) in ("returned", "raised"):
                    # The tool returned or raised but processing did not finish: neither the result
                    # on ``inputs.tool_msg`` nor the unprocessed error may reach the context.
                    tool_message = tracker.message(tool_calls[i].id)
                elif isinstance(tool_ctx.inputs, ToolCallInputs):
                    tool_result = tool_ctx.inputs.tool_result
                    tool_message = resolve_tool_message(tool_ctx.inputs, result)

                if tool_message is None:
                    tool_message = ToolMessage(
                        content=error_msg,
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
                        content=str(force_finish_result),
                        tool_call_id=tool_calls[i].id,
                    )

                final_results.append((tool_result, tool_msg))
                continue

            if isinstance(result, dict):
                ff = tool_ctx.consume_force_finish()
                force_finish_result = ff.result if ff is not None else result
                force_finish_requests[i] = force_finish_result
                tool_msg = ToolMessage(
                    content=str(force_finish_result),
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

    @staticmethod
    async def _report_final_tool_message(
            call_coro,
            tool_ctx: AgentCallbackContext,
            tool_call: ToolCall,
            tracker: _ToolResultTracker,
    ):
        """Report the final message once AFTER_TOOL_CALL / ON_TOOL_EXCEPTION rails have finished."""
        inputs = tool_ctx.inputs if isinstance(tool_ctx.inputs, ToolCallInputs) else None
        try:
            result = await call_coro
        except ToolInterruptException:
            raise
        except Exception as exc:
            failed = getattr(tool_ctx, "failed_events", None)
            if tracker.state(tool_call.id) == "raised" and exc is tracker.error(tool_call.id) and not failed:
                # The tool's own error came through and every rail chain on the way finished.
                message = resolve_tool_message(inputs, exc) if inputs is not None else None
                if message is None:
                    message = ToolMessage(content=f"Ability execution error: {str(exc)}", tool_call_id=tool_call.id)
                tracker.processed(tool_call, message)
            # Otherwise a rail chain failed after the tool returned or raised: the note stays.
            raise
        message = resolve_tool_message(inputs, None) if inputs is not None else None
        if message is None and isinstance(result, tuple) and len(result) == 2:
            message = result[1]
        if message is not None:
            tracker.processed(tool_call, message)
        return result

    async def _checked_execute_single_tool_call(
            self,
            ctx: AgentCallbackContext,
            tool_call: ToolCall,
            session: Session,
            tag=None,
            tracker: Optional[_ToolResultTracker] = None,
    ) -> Tuple[Any, ToolMessage]:
        """Run the extension check once before any host tool rails."""
        denied = await self._check_tool_call(ctx, tool_call)
        if denied is not None:
            return denied, ToolMessage(content=denied, tool_call_id=tool_call.id)
        return await self._railed_execute_single_tool_call(ctx, tool_call, session, tag, tracker)

    @staticmethod
    async def _check_tool_call(ctx: AgentCallbackContext, tool_call: ToolCall) -> str | None:
        """Apply extension admission; resumed calls keep their original check."""
        from openjiuwen.core.events import Event
        from openjiuwen.core.events.builtins.event_types.tool_check import (
            TOOL_CHECK,
            ToolCheckInput,
            ToolCheckOutput,
            ToolCheckTriggerContext,
        )
        from openjiuwen.core.runner import Runner

        resumed_calls = ctx.extra.get(RESUME_INTERRUPT_ANSWERS_KEY, {})
        answers = resumed_calls.get(tool_call.id, {})
        answer = answers.get(_TOOL_CHECK_INTERRUPT_OWNER)
        if answer is not None:
            from openjiuwen.harness.rails.security.tool_security_rail import PermissionInterruptRail

            payload = PermissionInterruptRail.parse_confirm_payload(answer.value)
            if payload is None:
                raise ToolInterruptException(request=answer.request, tool_call=tool_call)
            if payload.approved:
                return None
            return f"[PERMISSION_DENIED] {payload.feedback or 'User rejected the request.'}"
        if tool_call.id in resumed_calls:
            # This call passed admission before a host rail or client paused it.
            return None

        bus = Runner.get_extension_bus()
        if bus is None:
            return None

        async def invoke_original(_ctx: AgentCallbackContext) -> tuple[None, ToolCheckOutput]:
            return None, ToolCheckOutput(decision="allow")

        output = await bus.trigger(
            Event(TOOL_CHECK, ToolCheckInput(
                tool_call_id=tool_call.id,
                tool_name=tool_call.name,
                agent_id=getattr(getattr(ctx.agent, "card", None), "id", None),
            )),
            ctx.session,
            trigger_context=ToolCheckTriggerContext(callback_ctx=ctx, invoke_original=invoke_original),
        )
        if output.decision == "deny":
            return f"[PERMISSION_DENIED] {output.reason or 'Operation not allowed'}"
        if output.decision == "ask":
            raise ToolInterruptException(
                request=InterruptRequest(
                    message=output.reason or f"Approve tool call: {tool_call.name}?",
                    payload_schema={
                        "type": "object",
                        "properties": {
                            "approved": {"type": "boolean"},
                            "feedback": {"type": "string", "default": ""},
                        },
                        "required": ["approved"],
                    },
                    ui_options=[
                        {"value": "allow_once", "label": "本次允许"},
                        {"value": "reject", "label": "拒绝"},
                    ],
                    interrupt_owner=_TOOL_CHECK_INTERRUPT_OWNER,
                    interrupt_kind=InterruptKind.PERMISSION,
                ),
                tool_call=tool_call,
            )
        return None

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
            tracker: Optional[_ToolResultTracker] = None,
    ) -> Tuple[Any, ToolMessage]:
        """Execute one tool call under rail lifecycle events."""
        skip_result = None
        skip_requests = ctx.extra.get("_skip_tool_calls")
        tool_call_id = str(tool_call.id or "")
        if isinstance(skip_requests, dict) and tool_call_id:
            skip_result = skip_requests.pop(tool_call_id, None)
            if not skip_requests:
                ctx.extra.pop("_skip_tool_calls", None)
        if not skip_result:
            # Backward compatibility for rails that still use the legacy
            # invocation-wide scalar. Parallel calls share ctx.extra.
            skip_result = ctx.extra.pop("_skip_tool", None)

        if skip_result:
            return ctx.inputs.tool_result, ctx.inputs.tool_msg

        if isinstance(ctx.inputs, ToolCallInputs):
            if ctx.inputs.tool_name:
                tool_call.name = ctx.inputs.tool_name
            if ctx.inputs.tool_args is not None:
                tool_call.arguments = ctx.inputs.tool_args

        if tracker is not None:
            # Each attempt starts without a result; an earlier attempt's outcome no longer applies.
            tracker.started(tool_call)
            if isinstance(ctx, _ObservedToolCallContext):
                ctx.failed_events.clear()
        try:
            if is_client_tool(self._tools.get(tool_call.name)):
                # Every before_tool_call rail let the call through: hand it to the client.
                result, tool_msg = await self._pause_client_tool_call(ctx, tool_call, session, tag)
            else:
                result, tool_msg = await self._execute_single_tool_call(
                    tool_call=tool_call,
                    session=session,
                    tag=tag,
                    callback_context=ctx,
                )
        except ToolInterruptException:
            raise
        except Exception as exc:
            # Recorded before exception rails run: the call raised, its error is not processed yet.
            if tracker is not None:
                tracker.raised(tool_call, exc)
            raise
        if tracker is not None:
            # Recorded before AFTER_TOOL_CALL rails run: the call returned, its result is not processed yet.
            tracker.returned(tool_call)

        if isinstance(ctx.inputs, ToolCallInputs):
            ctx.inputs.tool_call = tool_call
            ctx.inputs.tool_name = tool_call.name
            ctx.inputs.tool_args = tool_call.arguments
            ctx.inputs.tool_result = result
            ctx.inputs.tool_msg = tool_msg

        return result, tool_msg

    async def _pause_client_tool_call(
            self,
            ctx: AgentCallbackContext,
            tool_call: ToolCall,
            session: Session,
            tag=None,
    ) -> Tuple[Any, ToolMessage]:
        """Pause a client tool call with a ``client_tool`` interrupt carrying its final arguments.

        Arguments that do not match the card's input schema end the call with
        a tool error naming the failing JSON path, so the client only ever
        receives valid input. ``build_request`` can refuse the call with
        ``ClientToolUnavailable``, which ends the call with that tool error
        instead.
        """
        try:
            arguments, repaired_arguments = self._parse_tool_arguments_with_repair(tool_call.arguments)
        except ValueError as exc:
            raise self._build_execution_error(tool_call, str(exc)) from exc
        if repaired_arguments is not None:
            tool_call.arguments = repaired_arguments
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise self._build_execution_error(
                tool_call, f"Client tool '{tool_call.name}' arguments must be a JSON object"
            )
        card = self._tools[tool_call.name]
        schema = card.input_params if isinstance(card.input_params, dict) else SchemaUtils.get_schema_dict(
            card.input_params
        )
        try:
            jsonschema.validate(arguments, schema)
        except jsonschema.ValidationError as exc:
            raise self._build_execution_error(
                tool_call, f"Client tool '{tool_call.name}' arguments are invalid at {exc.json_path}: {exc.message}"
            ) from exc

        client_request: Dict[str, Any] = {}
        client_tool = self._client_tool(card, tag)
        if client_tool is not None:
            context = ClientToolContext(tool_call=tool_call, session=session, agent=ctx.agent, callback_context=ctx)
            try:
                client_request = await _maybe_await(client_tool.build_request(arguments, context))
            except ClientToolUnavailable as exc:
                logger.info("Client tool '%s' (%s) not sent to the client: %s", tool_call.name, tool_call.id, exc)
                output = client_tool_unavailable_output(exc)
                return output, ToolMessage(
                    content=self._render_tool_result(client_tool, tool_call, output),
                    tool_call_id=tool_call.id,
                )
        request = ClientToolRequest(
            message=f"Run `{tool_call.name}` on the client and send back its result.",
            payload_schema=ClientToolResult.model_json_schema(),
            tool_name=tool_call.name,
            arguments=arguments,
            client_request=client_request,
        )
        raise ToolInterruptException(request=request, tool_call=tool_call)

    @rail(after=AgentCallbackEvent.AFTER_TOOL_CALL, on_exception=AgentCallbackEvent.ON_TOOL_EXCEPTION)
    async def _finish_client_tool_call(
            self,
            ctx: AgentCallbackContext,
            tool_call: ToolCall,
            session: Session,
            tag=None,
    ) -> Tuple[Any, ToolMessage]:
        """Finish a paused client tool call with the client's answer.

        Its ``before_tool_call`` rails ran when the call paused and do not run
        again: like a server tool that was already running when a rule
        changed, the call keeps its result and the rule applies to later
        calls. ``after_tool_call`` sees the result, success or failure. Plain
        text sent instead of an answer cancels the call so the conversation
        can go on.
        """
        answer = self._client_answer(ctx, tool_call)
        if answer.unaddressed:
            result = ClientToolResult(
                status=ClientToolStatus.CANCELLED,
                content=f"The user sent a message instead: {answer.value}",
            )
        else:
            result = ClientToolResult.coerce(answer.value)

        client_tool = self._client_tool(self._tools[tool_call.name], tag)
        if client_tool is not None:
            context = ClientToolContext(tool_call=tool_call, session=session, agent=ctx.agent, callback_context=ctx)
            # Complete with the arguments the client was asked to run. The default output reads a PDF's
            # text, which takes time, so it's made off the event loop: the default complete runs in a
            # thread, while one set on a subclass or an instance may be async, so it runs on the loop.
            if getattr(client_tool.complete, "__func__", None) is ClientTool.complete:
                raw_output = await asyncio.to_thread(client_tool.complete, answer.request.arguments, result, context)
            else:
                raw_output = await _maybe_await(client_tool.complete(answer.request.arguments, result, context))
            output = await asyncio.to_thread(as_client_tool_output, raw_output, result, tool_name=tool_call.name)
            content = self._render_tool_result(client_tool, tool_call, output)
        else:
            output = await asyncio.to_thread(default_client_output, result, tool_name=tool_call.name)
            content = render_tool_output(output)
        logger.info("Client tool '%s' (%s) finished: status=%s", tool_call.name, tool_call.id, result.status.value)
        tool_msg = ToolMessage(content=content, tool_call_id=tool_call.id)
        ctx.inputs.tool_result = output
        ctx.inputs.tool_msg = tool_msg
        return output, tool_msg

    @staticmethod
    def _client_tool(card: ToolCard, tag=None) -> Optional[ClientTool]:
        """The ``ClientTool`` behind a client tool card; ``None`` for a card-only client tool."""
        from openjiuwen.core.runner import Runner
        tool = Runner.resource_mgr.get_tool(tool_id=card.id or card.name, tag=tag)
        return tool if isinstance(tool, ClientTool) else None

    @staticmethod
    def _client_answer(ctx: AgentCallbackContext, tool_call: ToolCall) -> Optional[InterruptAnswer]:
        return ctx.extra.get(RESUME_INTERRUPT_ANSWERS_KEY, {}).get(tool_call.id, {}).get(CLIENT_TOOL_INTERRUPT_OWNER)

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
        return result, ToolMessage(content=str(result), tool_call_id=tool_call.id)

    async def _execute_single_tool_call(
        self,
        tool_call: ToolCall,
        session: Session,
        tag=None,
        callback_context: AgentCallbackContext | None = None,
    ) -> Tuple[Any, ToolMessage]:
        """Execute with the owning agent's environment, never the caller's."""
        from openjiuwen.core.sys_operation.execution_environment import execution_environment_scope

        resolver = self.execution_environment_resolver
        environment = await resolver() if resolver is not None else ExecutionEnvironment()
        with execution_environment_scope(environment):
            return await self._execute_single_tool_call_bound(
                tool_call, session, tag, callback_context,
            )

    async def _try_background_call(
        self, tool: Tool, inputs: Any, tool_card: ToolCard, tool_call: ToolCall,
        session: Session, callback_context: AgentCallbackContext | None,
    ) -> Tuple[Any, ToolMessage] | None:
        runtime = self._tool_runtime
        if runtime is None or session is None or callback_context is None:
            return None
        if not isinstance(inputs, dict):
            return None
        if callback_context.extra.get("_allow_background_launch") is False:
            if background_request_value(tool, inputs):
                error = "Background execution is paused until a user message or interaction reply arrives."
                return ToolOutput(success=False, error=error), ToolMessage(content=error, tool_call_id=tool_call.id)
            return None  # Automatic handoff is disabled; a foreground command is still allowed.
        requested = runtime.background_timeout(tool, inputs)
        if requested is None:
            return None

        from openjiuwen.core.sys_operation.cwd import get_cwd
        from openjiuwen.core.sys_operation.execution_environment import current_execution_environment

        limit = min(requested, MAX_TOOL_CALL_TIMEOUT_HARD_LIMIT)
        resilience = tool_card.properties.get("resilience")
        if "call_timeout" in tool_card.model_fields_set or (isinstance(resilience, dict) and "timeout_s" in resilience):
            configured = self._resolve_call_timeout(tool_card)
            if configured is not None:
                limit = min(limit, configured)
        origin_turn_id = callback_context.extra.get("origin_turn_id") or ""
        invoke_kwargs = self._build_tool_invoke_kwargs(tool, limit, session, callback_context)
        result = await runtime.execute(
            tool,
            inputs,
            ToolExecutionContext(
                session, get_cwd(), limit, current_execution_environment(), callback_context,
                invoke_kwargs=invoke_kwargs,
            ),
            origin_turn_id=origin_turn_id,
            tool_call_id=tool_call.id,
        )
        if isinstance(result, BackgroundLaunch):
            return result, ToolMessage(
                content=(
                    f"Started background job {result.task_id}. You will be notified automatically when it finishes. "
                    "Do not poll the job, search for output files, or run sleep to wait. "
                    "If the user asked for the task ID, report it now. If there is no other work, end this turn."
                ),
                tool_call_id=tool_call.id,
                metadata={"background_task_id": result.task_id, "background_pending": True},
            )
        return result, ToolMessage(
            content=self._render_tool_result(tool, tool_call, result),
            tool_call_id=tool_call.id,
        )

    async def _execute_single_tool_call_bound(
            self,
            tool_call: ToolCall,
            session: Session,
            tag=None,
            callback_context: Optional[AgentCallbackContext] = None,
    ) -> Tuple[Any, ToolMessage]:
        tool_name = tool_call.name
        from openjiuwen.core.foundation.tool.execution_context import tool_execution_context

        mcp_tool_scope = self._resolve_mcp_tool_scope(tool_name)
        if mcp_tool_scope is not None:
            mcp_server_id, underlying_tool_name = mcp_tool_scope
            allowed_tool_names = self._mcp_tool_allowlists.get(mcp_server_id)
            if allowed_tool_names is not None and underlying_tool_name not in allowed_tool_names:
                raise self._build_execution_error(
                    tool_call,
                    f"MCP tool '{underlying_tool_name}' is not allowed for server '{mcp_server_id}'",
                )

        # Parse arguments
        try:
            tool_args, repaired_arguments = self._parse_tool_arguments_with_repair(tool_call.arguments)
            if repaired_arguments is not None:
                tool_call.arguments = repaired_arguments
        except ValueError as exc:
            logger.error(f"Tool '{tool_name}' got malformed arguments: {exc}")
            raise self._build_execution_error(tool_call, str(exc)) from exc

        # Check ability type and execute accordingly
        if tool_name in self._tools:
            # Execute Tool - get instance from Runner.resource_mgr
            tool_card = self.get_tool_timeout_card(self._tools[tool_name])
            tool_id = tool_card.id or tool_card.name
            from openjiuwen.core.runner import Runner
            tool = Runner.resource_mgr.get_tool(tool_id=tool_id, tag=tag, session=session)
            if not tool:
                raise self._build_execution_error(
                    tool_call,
                    f"Tool instance not found in resource_mgr: {tool_id}",
                )
            call_timeout = self._resolve_call_timeout(tool_card)
            # Exempt tools (None) still get a fallback ceiling so they cannot
            # hang the round indefinitely. Explicit positive budgets are kept.
            budget_is_hard_limit = call_timeout is None
            if call_timeout is None:
                call_timeout = MAX_TOOL_CALL_TIMEOUT_HARD_LIMIT
            try:
                background_result = await self._try_background_call(
                    tool, tool_args, tool_card, tool_call, session, callback_context,
                )
                if background_result is not None:
                    return background_result
                call_timeout = self._resolve_configured_invocation_timeout(
                    tool, tool_card, tool_args, call_timeout, budget_is_hard_limit=budget_is_hard_limit,
                )
                call_timeout = self._resolve_forwarded_timeout(
                    tool, tool_args, call_timeout, tag=tag, session=session,
                )
                if budget_is_hard_limit:
                    call_timeout = min(call_timeout, MAX_TOOL_CALL_TIMEOUT_HARD_LIMIT)
                invoke_kwargs = self._build_tool_invoke_kwargs(
                    tool, call_timeout, session, callback_context
                )
                async with tool_execution_context(
                    tool_name=tool_name, inputs=tool_args, session=session, tool_call_id=tool_call.id,
                ):
                    with anyio.fail_after(
                        self._resolve_outer_timeout(tool, call_timeout, budget_is_hard_limit=budget_is_hard_limit)
                    ):
                        result = await tool.invoke(tool_args, **invoke_kwargs)
            except TimeoutError as e:
                error_msg = self._timeout_error_message(tool_name, call_timeout)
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
            except ToolInterruptException:
                # User-interaction interrupts are control flow. In particular,
                # deferred tools can raise one from inside the tool_call wrapper.
                raise
            except Exception as e:
                # An MCP client that enforces its forwarded deadline raises a
                # TimeoutError, which MCPTool.invoke wraps in an
                # ExecutionError(TOOL_MCP_EXECUTION_ERROR): report it as the
                # timeout it is instead of a generic execution error.
                client_timeout = self._wrapped_timeout_cause(tool, e)
                if client_timeout is not None:
                    error_msg = self._timeout_error_message(tool_name, call_timeout, client_timeout)
                    logger.exception(error_msg)
                else:
                    error_msg = f"Tool execution error: {str(e)}"
                    logger.exception(error_msg)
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
                logger.exception(error_msg)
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
            parent_invocation_id = current_usage_invocation_id()
            delegation_token = bind_usage_delegation(
                build_usage_delegation_attribution(
                    agent_id=agent_id,
                    parent_session_id=session.get_session_id(),
                    delegation_id=str(tool_call.id),
                    parent_invocation_id=parent_invocation_id,
                )
            )
            try:
                child_session_id = f"{session.get_session_id()}:{tool_call.id}"
                tool_args["conversation_id"] = child_session_id
                agent_config_fn = getattr(agent, "config", None)
                agent_config = agent_config_fn() if callable(agent_config_fn) else getattr(agent, "_config", None)
                affinity_enabled = (
                    getattr(
                        getattr(agent_config, "kv_cache_affinity_config", None),
                        "enable_kv_cache_affinity",
                        False,
                    )
                    is True
                )
                if affinity_enabled:
                    tool_args.setdefault("delegation_id", str(tool_call.id))
                    if parent_invocation_id:
                        tool_args.setdefault("parent_invocation_id", parent_invocation_id)

                stream_writer_manager = self._get_stream_writer_manager(session)
                child_session_kwargs = kv_cache_child_session.build_child_session_kwargs(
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
                logger.exception(error_msg)
                raise self._build_execution_error(
                    tool_call,
                    error_msg,
                ) from e
            finally:
                reset_usage_delegation(delegation_token)
            return result, ToolMessage(content=str(result), tool_call_id=tool_call.id)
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
                message = f"Ability not found in resource_mgr: {tool_name}"
                names = (
                    callback_context.extra.get(_MODEL_VISIBLE_TOOL_NAMES_KEY)
                    if callback_context is not None else None
                )
                if names is not None:
                    message += f". Available tools: {', '.join(names) or '(none)'}"
                raise self._build_execution_error(tool_call, message)
            # Use the same card policy and input-aware budget as registered tools.
            tool_card = self.get_tool_timeout_card(tool.card)
            call_timeout = self._resolve_call_timeout(tool_card)
            # Exempt tools (None) still get the fallback ceiling.
            budget_is_hard_limit = call_timeout is None
            if call_timeout is None:
                call_timeout = MAX_TOOL_CALL_TIMEOUT_HARD_LIMIT
            try:
                call_timeout = self._resolve_configured_invocation_timeout(
                    tool, tool_card, tool_args, call_timeout, budget_is_hard_limit=budget_is_hard_limit,
                )
                call_timeout = self._resolve_forwarded_timeout(
                    tool, tool_args, call_timeout, tag=tag, session=session,
                )
                if budget_is_hard_limit:
                    call_timeout = min(call_timeout, MAX_TOOL_CALL_TIMEOUT_HARD_LIMIT)
                invoke_kwargs = self._build_tool_invoke_kwargs(
                    tool, call_timeout, session, callback_context
                )
                async with tool_execution_context(
                    tool_name=tool_name, inputs=tool_args, session=session, tool_call_id=tool_call.id,
                ):
                    with anyio.fail_after(
                        self._resolve_outer_timeout(tool, call_timeout, budget_is_hard_limit=budget_is_hard_limit)
                    ):
                        result = await tool.invoke(tool_args, **invoke_kwargs)
            except TimeoutError as e:
                error_msg = self._timeout_error_message(tool_name, call_timeout)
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
                # Same contract as the registered-tool branch: a timeout reported
                # by the MCP client is surfaced as a timeout, not a generic error.
                client_timeout = self._wrapped_timeout_cause(tool, e)
                if client_timeout is not None:
                    error_msg = self._timeout_error_message(tool_name, call_timeout, client_timeout)
                    logger.exception(error_msg)
                else:
                    error_msg = f"Tool execution error: {str(e)}"
                    logger.exception(error_msg)
                raise self._build_execution_error(
                    tool_call,
                    error_msg,
                ) from e

        # Build ToolMessage for successful execution.
        tool_message = ToolMessage(
            content=self._render_tool_result(tool, tool_call, result),
            tool_call_id=tool_call.id,
        )
        extra = getattr(callback_context, "extra", None)
        if extra is not None:
            receipt = extra.pop("_relayed_background_receipt", None)
            if receipt is not None and receipt[0] is result:
                _, target_call_id, launch = receipt
                tool_message.metadata = {
                    "background_pending": True,
                    "background_task_id": launch.task_id,
                    "background_target_call_id": target_call_id,
                }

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
            model_prefix = mcp_model_tool_prefix(server_name)
            if tool_name.startswith(model_prefix):
                return mcp_server.server_id, tool_name.removeprefix(model_prefix)
        return None


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value
