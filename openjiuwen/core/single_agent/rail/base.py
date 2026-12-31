# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Rail & Callback base definitions for Agent lifecycle hooks.

Main classes included:
 - AgentCallbackEvent: lifecycle event types
 - AgentCallbackContext: Unified callback context
 - AgentRail: Class-based rail with tools/skills support
 - rail: Decorator for before/after/on_exception events

Created on: 2025-11-25
"""
from __future__ import annotations

import asyncio
import contextvars
import sys
import time
from abc import ABC
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from enum import Enum, StrEnum
from functools import wraps
from typing import (
    TYPE_CHECKING,
    Any,
    Awaitable,
    Callable,
    Dict,
    List,
    Optional,
    Union,
)

from openjiuwen.core.common.logging import logger
from openjiuwen.core.common.run_context import RunContext
from openjiuwen.core.context_engine import ModelContext
from openjiuwen.core.session import InteractiveInput
from openjiuwen.core.session.agent import Session
from openjiuwen.core.session.interaction.base import AgentInterrupt

if TYPE_CHECKING:
    from openjiuwen.core.single_agent.base import BaseAgent

# Above this, a rail chain is reported at INFO so a slow hook shows up without
# having to enable debug logging. A chain that does real work -- memory
# prefetch, context processing -- routinely runs for a few hundred
# milliseconds, so the bar sits well above that: an INFO line here means
# something is wrong, not that the agent is busy. Everything below still gets a
# DEBUG line for profiling runs.
SLOW_RAIL_CHAIN_SECONDS = 1.0

# Above this, a single rail's init is reported at INFO. Init is one-off setup
# rather than per-round glue, so the bar is lower than the rail-chain one: a
# rail that spends 100ms building tools or loading skills is worth naming even
# on a healthy start-up.
SLOW_RAIL_INIT_SECONDS = 0.1

# Above this, a whole batch of rail inits is reported at INFO. A dozen-plus
# rails each doing modest setup add up without any one of them being at fault,
# so the batch bar sits higher than the per-rail one.
SLOW_RAIL_INIT_BATCH_SECONDS = 0.25

# Set on ``AgentCallbackContext.extra`` by the streaming model call once
# user-visible reasoning or content has been written to the session.
# Transient provider retries must not run after this, or the same answer
# is written twice.
MODEL_VISIBLE_OUTPUT_EMITTED_KEY = "_model_visible_output_emitted"

_CURRENT_USAGE_INVOCATION_ID: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "current_usage_invocation_id",
    default=None,
)
_CURRENT_USAGE_ATTRIBUTION: contextvars.ContextVar[Dict[str, Any]] = contextvars.ContextVar(
    "current_usage_attribution",
    default={},
)
_CURRENT_USAGE_DELEGATION: contextvars.ContextVar[Dict[str, Any]] = contextvars.ContextVar(
    "current_usage_delegation",
    default={},
)


def current_usage_invocation_id() -> Optional[str]:
    """Return the invocation id active in the current async execution path."""
    return _CURRENT_USAGE_INVOCATION_ID.get()


def bind_usage_invocation_id(invocation_id: str) -> contextvars.Token:
    """Bind one invocation id until the returned token is reset."""
    return _CURRENT_USAGE_INVOCATION_ID.set(invocation_id)


def reset_usage_invocation_id(token: contextvars.Token) -> None:
    """Restore the parent invocation binding."""
    _CURRENT_USAGE_INVOCATION_ID.reset(token)


def current_usage_attribution() -> Dict[str, Any]:
    """Return the active agent's request lineage for the current async path."""
    return dict(_CURRENT_USAGE_ATTRIBUTION.get() or {})


def bind_usage_attribution(attribution: Dict[str, Any]) -> contextvars.Token:
    """Bind the active agent attribution until the returned token is reset."""
    return _CURRENT_USAGE_ATTRIBUTION.set(dict(attribution or {}))


def reset_usage_attribution(token: contextvars.Token) -> None:
    """Restore the parent agent attribution."""
    _CURRENT_USAGE_ATTRIBUTION.reset(token)


def current_usage_delegation() -> Dict[str, Any]:
    """Return metadata prepared for the child invocation about to start."""
    return dict(_CURRENT_USAGE_DELEGATION.get() or {})


def bind_usage_delegation(delegation: Dict[str, Any]) -> contextvars.Token:
    """Bind one child-delegation attribution without replacing the parent."""
    return _CURRENT_USAGE_DELEGATION.set(dict(delegation or {}))


def reset_usage_delegation(token: contextvars.Token) -> None:
    """Restore the previous child-delegation binding."""
    _CURRENT_USAGE_DELEGATION.reset(token)


def build_usage_delegation_attribution(
    *,
    agent_id: str | None,
    parent_session_id: str | None,
    delegation_id: str | None,
    parent_attribution: Dict[str, Any] | None = None,
    parent_invocation_id: str | None = None,
) -> Dict[str, Any]:
    """Build request-local metadata for a delegated child Agent.

    The result is carried by a ``ContextVar`` at in-process boundaries and can
    be serialized by task schedulers at process/async boundaries.  It is kept
    out of the legacy ``Agent.invoke`` payload so callers that do not opt into
    cache-affinity fields retain their old input shape.
    """
    parent = dict(parent_attribution or current_usage_attribution())
    parent_path = list(parent.get("agent_path") or [])
    child_id = str(agent_id or "agent")
    agent_path = parent_path + [child_id] if parent_path else [child_id]
    parent_depth = int(parent.get("depth") or 0)
    resolved_parent_invocation_id = (
        parent_invocation_id
        or current_usage_invocation_id()
        or parent.get("invocation_id")
    )
    return {
        "agent_id": agent_id,
        "product_session_id": (
            parent.get("product_session_id")
            or parent.get("execution_session_id")
            or parent_session_id
        ),
        "parent_session_id": parent_session_id,
        "parent_invocation_id": resolved_parent_invocation_id,
        "delegation_id": delegation_id,
        "agent_path": agent_path,
        "depth": parent_depth + 1 if parent_path else 0,
        "parent_cache_identity": parent.get("cache_identity"),
        "cache_mode": parent.get("cache_mode") or "provider",
        "cache_scope": parent.get("cache_scope") or "session",
    }


def init_rail(rail_instance: "AgentRail", agent: Any) -> float:
    """Run one rail's ``init`` and report what it cost.

    ``init`` is a plain synchronous call rather than a callback-framework
    hook, and necessarily so: it takes the agent itself (not a context), and
    it is the step that registers the rail's hooks *into* that framework, so
    it has to run before the framework knows the rail exists. That leaves it
    outside the chain timing in :meth:`AgentCallbackContext.fire` even though
    init is where rails do their heaviest work — building tools, loading
    skills, assembling prompt sections. This is the matching half of that
    timing, and the single place every init call site should go through.

    The elapsed time is recorded even when ``init`` raises, so a rail that
    fails slowly is still attributable.

    Args:
        rail_instance: Rail whose ``init`` should run. Named this way rather
            than ``rail`` so it does not shadow the module-level ``@rail``
            decorator.
        agent: Agent handed to ``init``; also the owner the rail registers
            its tools and prompt sections against.

    Returns:
        Elapsed seconds, so a batch caller can assemble a breakdown.
    """
    started_at = time.monotonic()
    try:
        rail_instance.init(agent)
    finally:
        elapsed = time.monotonic() - started_at
        log = logger.info if elapsed >= SLOW_RAIL_INIT_SECONDS else logger.debug
        log(
            "[RailInit] %s finished, elapsed_ms=%.1f",
            type(rail_instance).__name__,
            elapsed * 1000,
        )
    return elapsed


def log_rail_init_breakdown(entries: List[tuple]) -> None:
    """Report what a batch of rail inits cost, slowest rail first.

    A single total across a dozen-plus rails says nothing about which one to
    look at, so the per-rail split is the point of this line.

    Args:
        entries: ``(rail class name, elapsed seconds)`` in initialization
            order; an empty list logs nothing.
    """
    if not entries:
        return
    total = sum(elapsed for _, elapsed in entries)
    ranked = sorted(entries, key=lambda item: item[1], reverse=True)
    breakdown = " ".join("%s=%.1f" % (name, elapsed * 1000) for name, elapsed in ranked)
    log = logger.info if total >= SLOW_RAIL_INIT_BATCH_SECONDS else logger.debug
    log(
        "[RailInit] %d rails initialized, total_ms=%.1f %s",
        len(entries),
        total * 1000,
        breakdown,
    )


class RunKind(Enum):
    """Run kind enumeration for different execution modes."""
    NORMAL = "normal"
    HEARTBEAT = "heartbeat"
    CRON = "cron"
    GOAL = "goal"


# ================================================================
# Typed Event Inputs
# ================================================================
@dataclass
class InvokeInputs:
    """Data for BEFORE/AFTER_INVOKE events.

    Before: query + conversation_id filled.
    After: result also filled.

    Attributes:
        query: User query string
        conversation_id: Optional conversation/session ID
        result: Agent invoke result (filled after invoke)
        run_kind: Run kind (normal or heartbeat)
        run_context: Structured runtime context
        parent_session_id: Optional parent session id for lineage-aware runtimes
        invocation_id: Optional agent execution id
        parent_invocation_id: Optional parent execution id
        delegation_id: Optional task/delegation id
        agent_path: Optional root-to-current agent path
        depth: Invocation tree depth
        turn_number: 1-based number of the logical user turn
    """
    query: Optional[str, InteractiveInput]
    conversation_id: Optional[str] = None
    result: Optional[Dict[str, Any]] = None
    run_kind: Optional[RunKind] = None
    run_context: Optional[RunContext] = None
    parent_session_id: Optional[str] = None
    invocation_id: Optional[str] = None
    parent_invocation_id: Optional[str] = None
    delegation_id: Optional[str] = None
    agent_path: Optional[List[str]] = None
    depth: int = 0
    turn_number: Optional[int] = None

    def is_heartbeat(self) -> bool:
        """Check if this is a heartbeat run."""
        return self.run_kind == RunKind.HEARTBEAT

    def is_lightweight_context(self) -> bool:
        """Check if lightweight context mode is enabled."""
        if self.run_context and self.run_context.context_mode:
            return self.run_context.context_mode == "lightweight"
        return False

    def is_cron(self) -> bool:
        """Check if this is a cron run."""
        return self.run_kind == RunKind.CRON


@dataclass
class ModelCallInputs:
    """Input data for BEFORE/AFTER_MODEL_CALL events.

    Attributes:
        messages: Preview message list before the final LLM window is rebuilt
        tools: Optional tool definitions
        model_context: Current ModelContext used to build the final LLM window
        response: LLM response (filled after call)
        context_usage_report: Request-local report for the final context window
        context_usage_request_id: Request-local context usage event id
        context_usage_sequence: Request-local execution sequence
        react_iteration: 1-based inner ReAct loop iteration
    """
    messages: List[Any] = field(default_factory=list)
    tools: Optional[List[Any]] = None
    model_context: Optional[ModelContext] = None
    response: Optional[Any] = None
    context_usage_report: Optional[Any] = None
    context_usage_request_id: Optional[str] = None
    context_usage_sequence: Optional[int] = None
    context_usage_attribution: Dict[str, Any] = field(default_factory=dict)
    react_iteration: int = 0


@dataclass
class ToolCallInputs:
    """Input data for BEFORE/AFTER_TOOL_CALL events.

    Note that ``tool_msg`` (specifically ``tool_msg.content``) is the
    model-facing payload sent back to the LLM. In ``after_tool_call``,
    modifying ``tool_result`` alone does NOT automatically update
    ``tool_msg.content``; call :meth:`rewrite_tool_result` or update both
    fields explicitly when redacting or transforming tool output.

    Attributes:
        tool_call: Raw tool call object
        tool_name: Name of the tool to execute
        tool_args: Arguments for the tool
        tool_result: Tool execution result (filled after call)
        tool_msg: Tool message sent to the model (filled after call)
        react_iteration: 1-based inner ReAct loop iteration
    """
    tool_call: Optional[Any] = None
    tool_name: str = ""
    tool_args: Any = None
    tool_result: Optional[Any] = None
    tool_msg: Optional[Any] = None
    react_iteration: int = 0

    def rewrite_tool_result(
        self,
        value: Any,
        *,
        render: Optional[Callable[[Any], str]] = None,
    ) -> None:
        """Update ``tool_result`` and keep model-facing ``tool_msg`` in sync.

        Args:
            value: Replacement structured tool result.
            render: Optional custom renderer mapping ``value`` to the string
                stored in ``tool_msg.content``. Defaults match
                ``Tool.render_for_llm``: ``str`` values pass through,
                ``ToolOutput`` / ``McpToolResult`` use ``render_tool_output``,
                plain dicts containing a ``multimodal`` list strip that list
                via ``render_payload_text``, and other values use ``str(value)``.
        """
        if render is not None:
            content = render(value)
        elif isinstance(value, str):
            content = value
        else:
            from openjiuwen.core.foundation.tool.base import (
                EMPTY_SUCCESS_TEXT,
                render_payload_text,
                render_tool_output,
            )
            from openjiuwen.core.foundation.tool.mcp.base import McpToolResult
            from openjiuwen.core.foundation.tool.schema import ToolOutput

            if isinstance(value, (ToolOutput, McpToolResult)):
                content = render_tool_output(value)
            elif isinstance(value, dict) and isinstance(value.get("multimodal"), list):
                text_only = {k: v for k, v in value.items() if k != "multimodal"}
                content = render_payload_text(text_only) or EMPTY_SUCCESS_TEXT
            else:
                content = str(value)

        new_msg = self.tool_msg
        if self.tool_msg is not None:
            if hasattr(self.tool_msg, "model_copy"):
                new_msg = self.tool_msg.model_copy(update={"content": content}, deep=True)
            elif isinstance(self.tool_msg, dict):
                new_msg = {**self.tool_msg, "content": content}
            else:
                self.tool_msg.content = content
        else:
            call_id = getattr(self.tool_call, "id", None)
            if call_id is not None:
                from openjiuwen.core.foundation.llm import ToolMessage

                new_msg = ToolMessage(content=content, tool_call_id=call_id)

        self.tool_result = value
        self.tool_msg = new_msg


@dataclass
class TaskIterationInputs:
    """Input data for task-iteration lifecycle events.

    Used by agents that support an outer task loop
    (for example DeepAgent extensions).

    Attributes:
        iteration: 1-based outer-loop iteration index
        loop_event: Event object that triggered this iteration
        conversation_id: Optional conversation/session ID
        result: Iteration result (filled after iteration)
        query: Effective query for this iteration.  Rails may
            modify this field in ``before_task_iteration`` to
            alter the query sent to the inner agent.
        is_follow_up: True when this iteration was triggered by
            a controller follow-up rather than the original user
            query.  ``task_instruction`` templates should not be
            applied to follow-up queries.
        run_kind: Run kind propagated from task metadata
            (e.g. ``RunKind.GOAL``).  Set by the executor so
            that rails like ``TaskCompletionRail`` can identify
            goal rounds without reading task metadata directly.
        run_context: Structured runtime context propagated from task metadata.
    """
    iteration: int
    loop_event: Any
    conversation_id: Optional[str] = None
    result: Optional[Dict[str, Any]] = None
    query: Optional[str] = None
    is_follow_up: bool = False
    run_kind: Any = None
    run_context: RunContext | None = None


@dataclass
class UserMessageInputs:
    """Input data for the ON_USER_MESSAGE event.

    Fired once per batch of consumed inputs, *before* they are joined into the
    single ``UserMessage`` that enters the conversation. This is the only point
    at which a rail can act on inputs *as inputs*: afterwards they are one
    ordinary history message that may be compacted, summarized or dropped, and
    reaching back to it by position is not safe.

    Attributes:
        parts: The queued inputs, oldest first, as a **mutable** list. Rails
            edit it in place: drop an entry that a later one supersedes, or
            ``insert(0, ...)`` context the model should read first. Whatever
            survives is joined with newlines into the message body, so an entry
            is a whole input — dropping one costs nothing to the rest.
        source: Where the batch came from — ``"query"`` (a new round or a
            follow-up), ``"steering"`` (injected mid-round), or ``"resume"``
            (a workflow interrupt being resumed).
    """
    parts: list[str] = field(default_factory=list)
    source: str = "query"


@dataclass
class SteeringDrainInputs:
    """Input data for the BEFORE_STEERING_DRAIN event.

    Fired before each model call that has steering waiting, and *only* then —
    an empty queue skips the event entirely. It asks the rails one question:
    how much of the backlog does this model call absorb? Whatever a rail does
    not let through stays queued in order, and the loop keeps running while the
    queue is non-empty, so the rest arrives at the following model calls.

    This is deliberately the moment *before* the queue is touched. Capping the
    batch afterwards would mean draining everything and pushing the surplus
    back, and the surplus would then sit behind whatever arrived meanwhile.

    Attributes:
        pending: How many messages are queued right now. Read-only context for
            the decision — a rail that only caps large bursts reads it.
        limit: The most this drain may take. ``None`` (the default) takes
            everything, which is what a run with no opinion on the matter does.
            Rails run in priority order and each sees what the previous one
            left, so the value standing at the end is the one that applies.
            A non-empty queue always yields at least one message regardless:
            consumption has to make progress or the loop would spin on a
            backlog it refuses to touch.
    """
    pending: int = 0
    limit: int | None = None


class SteeringInput(str):
    """Carry one steering message with its request-local runtime context."""

    run_context: RunContext | None

    def __new__(
        cls,
        content: str,
        run_context: RunContext | None = None,
    ) -> "SteeringInput":
        value = super().__new__(cls, content)
        value.run_context = run_context
        return value

    @property
    def content(self) -> str:
        """Return the plain message content."""
        return str(self)


@dataclass
class RetryRequest:
    """Retry directive produced by on_exception rails."""

    delay_seconds: float = 0.0


@dataclass
class ForceFinishRequest:
    """Signal to terminate the agent loop and return a result immediately."""

    result: Dict[str, Any]


class AgentTerminationReason(StrEnum):
    """How one invoke ended (semantics aligned with Java).

    Serialized value == member name in lowercase snake case. The first value,
    ``max_iterations``, is the pre-existing string carried by the
    iteration-limit result dict; the rest are new.

    The value set is an additive wire contract: new members may be introduced
    in a minor release, so consumers must ignore unknown values.
    """

    TEXT_TERMINATION = "text_termination"  # model produced a final answer
    MAX_ITERATIONS = "max_iterations"  # iteration budget exhausted
    FORCE_FINISH = "force_finish"  # a rail requested immediate finish
    TOOL_INTERRUPT = "tool_interrupt"  # paused waiting for external input
    MODEL_ERROR = "model_error"  # model call failed / no usable answer
    ERROR = "error"  # any other exception finished the run
    CANCELLED = "cancelled"  # the caller cancelled this run
    STREAM_STOPPED = "stream_stopped"  # a model answer was stopped partway and nothing followed


#: Request-scoped carrier. ``AgentCallbackContext`` is a
#: local object of ``_inner_invoke``; the terminal-frame writer, the public
#: wrapper ``write_invoke_result_to_stream`` (called by harness/deep_agent.py
#: after invoke returns on the same task) and the cancel path must read the
#: record without an instance reference. Context variables propagate along the
#: coroutine task, matching the framework's usage-attribution idiom.
_termination_reason_var: contextvars.ContextVar[Optional[AgentTerminationReason]] = contextvars.ContextVar(
    "agent_termination_reason", default=None
)
_last_terminal_result_var: contextvars.ContextVar[Optional[Any]] = contextvars.ContextVar(
    "agent_last_terminal_result", default=None
)


def reset_termination_reason() -> Optional[AgentTerminationReason]:
    """Start-of-loop reset (Java ``initializeLoop`` equivalent).

    Returns the value the caller's scope had, for
    :func:`restore_termination_scope`: an invoke awaited inside a tool of
    another agent runs on the caller's task and therefore on the caller's
    context; without the restore the nested run's reason would leak into the
    outer run. Value semantics (not a ``Token``) because an async generator
    resumes in the *caller's* context, so a scope can legitimately close in a
    different context than it opened — a token reset would raise there.
    """
    previous = _termination_reason_var.get(None)
    _termination_reason_var.set(None)
    return previous


def restore_termination_scope(previous: Optional[AgentTerminationReason]) -> None:
    """Give the caller's scope back what :func:`reset_termination_reason` saved."""
    _termination_reason_var.set(previous)


#: Attribute used to carry a run's reason out of a raising invoke: the stream
#: terminal-frame lanes catch the exception after the scope was restored.
_EXC_REASON_ATTR = "_openjiuwen_termination_reason"


def attach_termination_reason(exc: BaseException, reason: AgentTerminationReason) -> None:
    """Publish ``reason`` on a raising exception for the terminal-frame lanes."""
    try:
        setattr(exc, _EXC_REASON_ATTR, reason)
    except AttributeError:  # exceptions with __slots__ / C-level types
        pass


def termination_reason_of(exc: Optional[BaseException]) -> Optional[AgentTerminationReason]:
    """The reason published by :func:`attach_termination_reason`, if any."""
    return getattr(exc, _EXC_REASON_ATTR, None)


def record_termination_reason(reason: AgentTerminationReason) -> bool:
    """Record the reason once per run; later calls are ignored.

    Returns True when this call set the value (first wins).
    """
    if _termination_reason_var.get(None) is not None:
        return False
    _termination_reason_var.set(reason)
    return True


def current_termination_reason() -> Optional[AgentTerminationReason]:
    """The reason recorded for the current run, or None before it is known."""
    return _termination_reason_var.get(None)


def claim_terminal_frame(result: Any) -> bool:
    """Claim the single ``answer``-class terminal frame for one run result.

    The claim is bound to the result object, not to a flag: a run result is
    written at most once (a second write of the *same* dict is dropped), while
    a later run in the same task — it has its own result object — still gets
    its frame. A flag would leak across sequential runs on a workflow session,
    which shares the caller's task.
    """
    if _last_terminal_result_var.get(None) is result:
        return False
    _last_terminal_result_var.set(result)
    return True


def force_finish_reason(result: Dict[str, Any]) -> AgentTerminationReason:
    """Disambiguation for the forceFinish channel ("cancellation declaration").

    A rail declares a cancellation by carrying ``result_type == "cancelled"``
    in its own result; every other forceFinish delivery records FORCE_FINISH.
    The value is a declaration the rail writes, never inferred by the framework.
    """
    if isinstance(result, dict) and result.get("result_type") == AgentTerminationReason.CANCELLED:
        return AgentTerminationReason.CANCELLED
    return AgentTerminationReason.FORCE_FINISH


def reason_for_result(result: Any, fallback: AgentTerminationReason) -> AgentTerminationReason:
    """Category → reason mapping for rail-supplied results (Java
    ``terminationReasonForResult`` equivalent). Used only as a fallback when a
    branch returns a dict the framework produced no record for; it never
    overrides a recorded reason.
    """
    rtype = result.get("result_type") if isinstance(result, dict) else None
    if rtype == "answer":
        return AgentTerminationReason.TEXT_TERMINATION
    if rtype in ("interrupt", "external_tool_call_required"):
        return AgentTerminationReason.TOOL_INTERRUPT
    # Java's terminationReasonForResult has exactly these two mappings; a
    # "cancelled" declaration travels the forceFinish channel (force_finish_reason).
    return fallback


def terminal_frame_reason(result: Any) -> AgentTerminationReason:
    """Fallback reason for the single terminal-frame writer.

    The writer's documented order is: the payload key, then the scope record,
    then this mapping — ``answer`` → ``text_termination``, ``cancelled`` →
    ``cancelled``, ``interrupt``/``external_tool_call_required`` →
    ``tool_interrupt``, everything else → ``error``. ``cancelled`` is handled
    here and not in :func:`reason_for_result`, whose two mappings mirror Java.
    """
    if isinstance(result, dict) and result.get("result_type") == "cancelled":
        return AgentTerminationReason.CANCELLED
    return reason_for_result(result, AgentTerminationReason.ERROR)


#: Union type for all typed event inputs
EventInputs = Union[
    InvokeInputs,
    ModelCallInputs,
    ToolCallInputs,
    TaskIterationInputs,
    UserMessageInputs,
    SteeringDrainInputs,
    Dict[str, Any],
]


# ================================================================
# Agent Callback Event Types
# ================================================================
class AgentCallbackEvent(str, Enum):
    """Agent callback event types for agent lifecycle.

    Lifecycle Callbacks:
        BEFORE_INVOKE: Before agent.invoke() starts
        AFTER_INVOKE: After agent.invoke() completes
        BEFORE_TASK_ITERATION: Before one outer task-loop iteration starts
        AFTER_TASK_ITERATION: After one outer task-loop iteration completes
        AFTER_REACT_ITERATION: After one inner ReAct iteration completes
            (LLM + all tool calls + ToolMessage writes). Only fires on
            fully successful iterations, not on any break path.

    Input Callbacks:
        ON_USER_MESSAGE: Before one consumed input (a new round's query, a
            follow-up, a steering message, or a resumed workflow interrupt)
            is written into the conversation. Rails may rewrite its content;
            see :class:`UserMessageInputs`.
        BEFORE_STEERING_DRAIN: Before pending steering messages are taken off
            the queue, and only when some are pending. Rails cap how many this
            model call absorbs; see :class:`SteeringDrainInputs`.

    Model Interaction Callbacks:
        BEFORE_MODEL_CALL: Before LLM is called
        AFTER_MODEL_CALL: After LLM response is received
        ON_MODEL_EXCEPTION: When LLM call raises

    Tool Execution Callbacks:
        BEFORE_TOOL_CALL: Before a tool is executed
        AFTER_TOOL_CALL: After a tool execution completes
        ON_TOOL_EXCEPTION: When tool execution raises
    """
    BEFORE_INVOKE = "before_invoke"
    AFTER_INVOKE = "after_invoke"
    BEFORE_TASK_ITERATION = "before_task_iteration"
    AFTER_TASK_ITERATION = "after_task_iteration"
    AFTER_REACT_ITERATION = "after_react_iteration"
    ON_USER_MESSAGE = "on_user_message"
    BEFORE_STEERING_DRAIN = "before_steering_drain"
    BEFORE_MODEL_CALL = "before_model_call"
    AFTER_MODEL_CALL = "after_model_call"
    ON_MODEL_EXCEPTION = "on_model_exception"
    BEFORE_TOOL_CALL = "before_tool_call"
    AFTER_TOOL_CALL = "after_tool_call"
    ON_TOOL_EXCEPTION = "on_tool_exception"


@dataclass
class RetryRecord:
    """Immutable record of a single failed attempt inside the @rail retry loop.

    Collected on ``AgentCallbackContext.retry_history`` so the final
    error message can tell the LLM (and the operator) exactly how many
    times the call was retried, what failed each time, and how long
    the whole sequence took.
    """
    attempt_index: int
    exception_type: str
    exception_message: str
    timestamp: float


# ================================================================
# Agent Callback Context
# ================================================================
@dataclass
class AgentCallbackContext:
    """Unified context object passed to rail/callback hooks.

    Attributes:
        agent: Reference to the BaseAgent instance
        event: Current callback event (set by fire())
        inputs: Current event input data (changes per event)
        config: Runtime configuration
        session: Current Session object
        context: Current ModelContext
        extra: Cross-rail communication dict (persists
            across events within a single invoke)
        exception: Exception object (set on error events)
        retry_attempt: Current failed-attempt index
        retry_history: Chronological list of every failed attempt
            inside the @rail retry loop for this invoke.
        context_usage_report: Request-local token report shared by the
            before/after model-call hooks.
        context_usage_request_id: Request-local context usage event id.
        context_usage_sequence: Request-local execution sequence.
        context_usage_attribution: Request-local owner and invocation metadata.
    """
    agent: 'BaseAgent'
    event: Optional[AgentCallbackEvent] = None
    inputs: EventInputs = field(default_factory=dict)
    config: Any = None
    session: Optional[Session] = None
    context: Optional[ModelContext] = None
    extra: Dict[str, Any] = field(default_factory=dict)
    exception: Optional[Exception] = None
    retry_attempt: int = 0
    retry_history: List[RetryRecord] = field(default_factory=list)
    context_usage_report: Optional[Any] = None
    context_usage_request_id: Optional[str] = None
    context_usage_sequence: Optional[int] = None
    context_usage_attribution: Dict[str, Any] = field(default_factory=dict)
    invoke_start_time: float = 0.0
    _retry_request: Optional[RetryRequest] = field(
        default=None, init=False, repr=False
    )
    _force_finish_request: Optional[ForceFinishRequest] = field(
        default=None, init=False, repr=False
    )
    _model_continue_requested: bool = field(
        default=False, init=False, repr=False
    )
    _context_rebuild_requested: bool = field(default=False, init=False, repr=False)
    _model_stream_stop_reason: Optional[str] = field(default=None, init=False, repr=False)
    _termination_snapshot: Optional[AgentTerminationReason] = field(
        default=None, init=False, repr=False
    )
    _run_scope_depth: int = field(default=0, init=False, repr=False)
    _steering_queue: Optional[asyncio.Queue] = field(
        default=None, init=False, repr=False
    )
    _steering_buffer: deque[Any] = field(
        default_factory=deque, init=False, repr=False
    )

    async def fire(
        self, event: AgentCallbackEvent
    ) -> None:
        """Trigger all registered callbacks for an event.

        Args:
            event: The event to fire
        """
        self.event = event
        logger.debug("[RailChain] %s started", event)
        started_at = time.monotonic()
        try:
            await self.agent.agent_callback_manager.execute(
                event, self
            )
        finally:
            elapsed = time.monotonic() - started_at
            # A rail chain is expected to be cheap glue around the model call;
            # anything slower is worth surfacing without turning on debug logs.
            if elapsed >= SLOW_RAIL_CHAIN_SECONDS:
                logger.info(
                    "[RailChain] %s finished, elapsed_ms=%.1f",
                    event,
                    elapsed * 1000,
                )
            else:
                logger.debug(
                    "[RailChain] %s finished, elapsed_ms=%.1f",
                    event,
                    elapsed * 1000,
                )

    def request_retry(self, delay_seconds: float = 0.0) -> None:
        """Request the wrapped rail method to retry once more.

        This method is intended to be called inside
        ``on_model_exception`` / ``on_tool_exception`` hooks.

        Args:
            delay_seconds: Sleep duration before next attempt
        """
        if delay_seconds < 0:
            delay_seconds = 0.0
        self._retry_request = RetryRequest(
            delay_seconds=delay_seconds
        )

    def consume_retry_request(self) -> Optional[RetryRequest]:
        """Read and clear pending retry request."""
        request = self._retry_request
        self._retry_request = None
        return request

    def request_force_finish(self, result: Dict[str, Any]) -> None:
        """Request the agent loop to terminate and return *result* immediately.

        Can be called in any hook (e.g. before_model_call, after_tool_call).
        The agent loop checks this signal after every railed operation.
        If called in a ``before`` hook, the decorated method body is skipped.
        """
        self._force_finish_request = ForceFinishRequest(result=result)

    def consume_force_finish(self) -> Optional[ForceFinishRequest]:
        """Read and clear a pending force-finish request.

        Consumption is terminal by construction (every consumer returns the
        carried result), so consuming records the termination reason here —
        one place covers all forceFinish sites ("record on consumption").
        A rail declares cancellation by carrying ``result_type == "cancelled"``.
        """
        request = self._force_finish_request
        self._force_finish_request = None
        if request is not None:
            record_termination_reason(force_finish_reason(request.result))
        return request

    @staticmethod
    def finish(reason: AgentTerminationReason) -> None:
        """Record how this run ended.

        Must be called (by exactly one terminal branch) before AFTER_INVOKE
        fires; the reason is then carried by the terminal frame and by the
        result dict. Duplicate calls keep the first value.
        """
        if not record_termination_reason(reason):
            logger.debug(
                "termination_reason already recorded as %s; ignoring %s",
                current_termination_reason(), reason,
            )

    @property
    def termination_reason(self) -> Optional[AgentTerminationReason]:
        """The reason of this run.

        Live while the run's lifecycle is open; after it closes the value this
        context published is returned (the request scope itself is restored).
        """
        if self._run_scope_depth:
            current = current_termination_reason()
            if current is not None:
                return current
        return self._termination_snapshot

    def request_model_continue(self) -> None:
        """Require one more ReAct model iteration after a text response.

        Rails use this when a provider emits recoverable protocol text instead
        of a real tool call. The request is intentionally one-shot and does
        not bypass the agent iteration budget.
        """

        self._model_continue_requested = True

    def consume_model_continue_request(self) -> bool:
        """Read and clear the one-shot model continuation request."""

        requested = self._model_continue_requested
        self._model_continue_requested = False
        return requested

    def request_context_rebuild(self) -> None:
        """Ask the current model-call attempt to rebuild its final context window once.

        Execution-scoped controls use this after replacing ModelContext messages.
        This keeps request checks, usage reports, cache tracking and provider
        input aligned; the default call path is unchanged.
        """
        self._context_rebuild_requested = True

    def consume_context_rebuild_request(self) -> bool:
        """Read and clear a requested rebuild of the current final model request."""
        requested = self._context_rebuild_requested
        self._context_rebuild_requested = False
        return requested

    @property
    def has_context_rebuild_request(self) -> bool:
        """Check whether a callback requested rebuilding the current final model request."""
        return self._context_rebuild_requested

    def request_model_stream_stop(self, reason: str = "") -> None:
        """Stop the model answer that is streaming now, partway.

        The stream is closed at the next chunk. The answer's text so far is kept,
        its tool calls are dropped unrun, and the turn then takes a waiting user
        instruction, honours a force-finish, or ends with ``stream_stopped``. Only
        a streamed answer can be stopped: a request made while no answer streams
        is dropped when the next model call starts.

        Args:
            reason: Why the answer is stopped; passed on to callers that asked for
                typed stream updates.
        """
        if self._model_stream_stop_reason is None:
            self._model_stream_stop_reason = reason or "stopped"

    def consume_model_stream_stop(self) -> Optional[str]:
        """Read and clear a pending stop request; returns its reason, or None."""
        reason = self._model_stream_stop_reason
        self._model_stream_stop_reason = None
        return reason

    @property
    def has_model_stream_stop_request(self) -> bool:
        """Whether a stop of the streaming model answer is pending."""
        return self._model_stream_stop_reason is not None

    @property
    def has_retry_request(self) -> bool:
        """Whether an exception hook already asked to retry the failed call."""
        return self._retry_request is not None

    @property
    def is_paused(self) -> bool:
        """Whether the call paused for user or client input instead of finishing.

        True in ``after_tool_call`` of a paused call; the call resumes and ends
        with a real result later.
        """
        return isinstance(self.exception, AgentInterrupt)

    @property
    def has_force_finish_request(self) -> bool:
        """Check whether a force-finish request is pending."""
        return self._force_finish_request is not None

    # ---- Steering runtime control ----

    def bind_steering_queue(
        self, queue: asyncio.Queue,
    ) -> None:
        """Bind an external steering queue.

        Wires the same ``asyncio.Queue`` that the
        EventHandler writes to, so the inner agent loop
        can drain pending steering messages before each
        model call.

        Args:
            queue: The shared asyncio.Queue instance.
        """
        self._steering_queue = queue
        self._steering_buffer.clear()

    def push_steering(self, msg: str) -> None:
        """Push a steering message into the queue.

        Safe no-op if no queue is bound.

        Args:
            msg: Steering instruction text.
        """
        if self._steering_queue is not None:
            self._steering_queue.put_nowait(msg)

    def drain_steering(
        self, limit: int | None = None,
    ) -> List[str]:
        """Drain pending steering messages, oldest first.

        What is not taken stays queued in order, so the next drain resumes
        where this one stopped. A non-empty queue always yields at least one
        message: consumption has to make progress, or ``has_pending_steering``
        would keep the loop going over a backlog nothing ever consumes.
        Contextual inputs are batched only while their runtime context stays
        unchanged; consuming a contextual batch switches the callback context
        before the next model call.

        Args:
            limit: The most this call may take. ``None`` (the default) takes
                everything, which is the behaviour of a loop with no rail
                policy on the matter.

        Returns:
            List of steering message strings,
            empty if no queue bound or queue empty.
        """
        if self._steering_queue is None:
            return []
        take = None if limit is None else max(1, limit)
        msgs: List[str] = []
        contextual = False
        run_context: RunContext | None = None
        while self._steering_buffer or not self._steering_queue.empty():
            if take is not None and len(msgs) >= take:
                break
            try:
                if self._steering_buffer:
                    item = self._steering_buffer.popleft()
                else:
                    item = self._steering_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            item_contextual = isinstance(item, SteeringInput)
            item_context = item.run_context if item_contextual else None
            if msgs and (item_contextual != contextual or item_context != run_context):
                self._steering_buffer.appendleft(item)
                break
            if not msgs:
                contextual = item_contextual
                run_context = item_context
            msgs.append(item.content if item_contextual else item)
        if contextual and msgs:
            self.extra["run_context"] = run_context
        return msgs

    def has_pending_steering(self) -> bool:
        """Check whether steering messages are pending.

        Returns:
            True if a queue is bound and either its queue or lookahead buffer
            is non-empty.
        """
        if self._steering_queue is None:
            return False
        return bool(self._steering_buffer) or not self._steering_queue.empty()

    def steering_pending_count(self) -> int:
        """Return the number of buffered and queued steering messages."""
        if self._steering_queue is None:
            return 0
        return len(self._steering_buffer) + self._steering_queue.qsize()

    @property
    def steering_queue(self) -> Optional[asyncio.Queue]:
        """Return the bound steering queue, or None."""
        return self._steering_queue

    def _publish_invoke_reason(self, in_flight: Optional[BaseException]) -> None:
        """Close-of-run publication: classify, remember, and mark the exception."""
        if current_termination_reason() is None and in_flight is not None:
            # A nested run publishes its reason on its exception before this
            # scope closes; inherit it instead of relabelling as a plain error.
            inherited = termination_reason_of(in_flight)
            if inherited is not None:
                record_termination_reason(inherited)
            elif isinstance(in_flight, (asyncio.CancelledError, GeneratorExit)):
                record_termination_reason(AgentTerminationReason.CANCELLED)
            else:
                record_termination_reason(AgentTerminationReason.ERROR)
        self._termination_snapshot = current_termination_reason()
        if in_flight is not None and self._termination_snapshot is not None:
            attach_termination_reason(in_flight, self._termination_snapshot)

    @asynccontextmanager
    async def lifecycle(
        self,
        before: AgentCallbackEvent,
        after: AgentCallbackEvent,
    ):
        """Async context manager for before/after event pairs.

        Fires ``before`` on entry, ``after`` in finally block.
        Automatically saves and restores ``self.inputs`` so
        that inner steps (model_call, tool_call) can freely
        overwrite it without affecting the after event.

        Args:
            before: Event to fire on entry
            after: Event to fire on exit (always)
        """
        is_invoke_scope = before is AgentCallbackEvent.BEFORE_INVOKE and after is AgentCallbackEvent.AFTER_INVOKE
        # An invoke is one request scope. Opening it here covers every
        # agent that drives this lifecycle (ReActAgent, DeepAgent, agent teams),
        # and the restore hands the caller's scope back — a nested agent awaited
        # inside a tool runs on the caller's task and would otherwise leak.
        scope_previous = reset_termination_reason() if is_invoke_scope else None
        if is_invoke_scope:
            self._run_scope_depth += 1
        saved_inputs = self.inputs
        try:
            await self.fire(before)
        except BaseException as entry_exc:
            # The scope opened above must close even when the BEFORE
            # event itself fails (a guardrail can abort the invoke there); the
            # after event is not fired in that case, matching the old shape.
            if is_invoke_scope:
                self._publish_invoke_reason(entry_exc)
                self._run_scope_depth -= 1
                restore_termination_scope(scope_previous)
            raise
        exc_to_raise = None
        crossing_exc: Optional[BaseException] = None
        try:
            yield self
        except Exception as exc:
            exc_to_raise = exc
            crossing_exc = exc
            self.exception = exc
            raise
        except BaseException as exc:
            # CancelledError / GeneratorExit are not Exception; they still crossed
            # this boundary and are what the run's classification must see.
            crossing_exc = exc
            raise
        finally:
            self.inputs = saved_inputs
            # Fallback classification: a terminal branch should have recorded
            # already; when none did, the exception that crossed this boundary
            # decides. ``sys.exc_info()`` is not used: it reports whatever the
            # caller happens to be handling, so an invoke awaited inside a
            # caller's ``except`` block would inherit that unrelated exception.
            # A run that ended without an exception and without a record is not
            # classified here: agents other than ReActAgent record no reason of
            # their own, and their frame writer derives it from the result.
            if is_invoke_scope:
                self._publish_invoke_reason(crossing_exc)
            try:
                await self.fire(after)
            except Exception as callback_exc:
                if exc_to_raise is not None:
                    logger.error(
                        f"{after.value} callback error "
                        f"(masking original "
                        f"{type(exc_to_raise).__name__}): {callback_exc}",
                        exc_info=True
                    )
                else:
                    raise
            finally:
                if is_invoke_scope:
                    self._run_scope_depth -= 1
                    restore_termination_scope(scope_previous)


# ================================================================
# Callback Type Aliases
# ================================================================
AgentCallback = Callable[
    [AgentCallbackContext], Awaitable[None]
]
SyncAgentCallback = Callable[
    [AgentCallbackContext], None
]
AnyAgentCallback = Union[AgentCallback, SyncAgentCallback]


# ================================================================
# Event → Method Name Mapping
# ================================================================
EVENT_METHOD_MAP: Dict[AgentCallbackEvent, str] = {
    AgentCallbackEvent.BEFORE_INVOKE: "before_invoke",
    AgentCallbackEvent.AFTER_INVOKE: "after_invoke",
    AgentCallbackEvent.BEFORE_MODEL_CALL: "before_model_call",
    AgentCallbackEvent.AFTER_MODEL_CALL: "after_model_call",
    AgentCallbackEvent.ON_MODEL_EXCEPTION: "on_model_exception",
    AgentCallbackEvent.BEFORE_TOOL_CALL: "before_tool_call",
    AgentCallbackEvent.AFTER_TOOL_CALL: "after_tool_call",
    AgentCallbackEvent.ON_TOOL_EXCEPTION: "on_tool_exception",
    AgentCallbackEvent.BEFORE_TASK_ITERATION: "before_task_iteration",
    AgentCallbackEvent.AFTER_TASK_ITERATION: "after_task_iteration",
    AgentCallbackEvent.AFTER_REACT_ITERATION: "after_react_iteration",
    AgentCallbackEvent.ON_USER_MESSAGE: "on_user_message",
    AgentCallbackEvent.BEFORE_STEERING_DRAIN: "before_steering_drain",
}


# ================================================================
# AgentRail Base Class
# ================================================================
class AgentRail(ABC):
    """Base class for agent rails.

    Rails provide class-based lifecycle hooks with:
    - State management across callback invocations
    - Tools/skills that are auto-registered on the agent
    - Priority-based ordering, for both ``init`` and callbacks (higher = first)

    Attributes:
        priority: Execution priority (higher runs first). It orders two things
            that are really one question: when this rail's ``init`` runs
            relative to other rails', and when its callbacks run within a hook
            chain. ``init`` is where a rail registers its tools and prompt
            sections, so "my hook runs after that rail's" and "that rail's
            tools exist when I initialize" both follow from one number. Rails
            sharing a priority keep the order they were added in.

    Example::

        class LogRail(AgentRail):
            async def before_model_call(self, ctx):
                print("calling LLM...")

            async def after_model_call(self, ctx):
                print("LLM responded")

        await agent.register_rail(LogRail())
    """

    priority: int = 50

    def callback_priority(self, event: AgentCallbackEvent) -> int:
        """Return where this rail's callback for ``event`` runs in its chain.

        ``priority`` for every hook unless a rail needs one hook elsewhere --
        a reader of what the other callbacks of that hook produced runs after
        them without also initialising after them.

        Args:
            event: The event whose callback is being registered.

        Returns:
            The callback priority; higher runs first.
        """
        del event
        return self.priority

    def init(self, agent):
        pass

    def uninit(self, agent):
        pass

    # -- hook methods (override to activate) --

    async def before_invoke(
        self, ctx: AgentCallbackContext
    ) -> None:
        """Called before agent.invoke() starts."""
        pass

    async def after_invoke(
        self, ctx: AgentCallbackContext
    ) -> None:
        """Called after agent.invoke() completes."""
        pass

    async def on_user_message(
        self, ctx: AgentCallbackContext
    ) -> None:
        """Called before one consumed input is written into the conversation.

        ``ctx.inputs`` is a :class:`UserMessageInputs`; rails may rewrite
        ``ctx.inputs.message.content`` in place.
        """
        pass

    async def before_steering_drain(
        self, ctx: AgentCallbackContext
    ) -> None:
        """Called before pending steering messages leave the queue.

        ``ctx.inputs`` is a :class:`SteeringDrainInputs`; rails cap the batch
        by writing ``ctx.inputs.limit``.
        """
        pass

    async def before_model_call(
        self, ctx: AgentCallbackContext
    ) -> None:
        """Called before LLM is invoked with preview messages and model_context."""
        pass

    async def after_model_call(
        self, ctx: AgentCallbackContext
    ) -> None:
        """Called after LLM response is received."""
        pass

    async def on_model_exception(
        self, ctx: AgentCallbackContext
    ) -> None:
        """Called when LLM call raises an exception."""
        pass

    async def before_tool_call(
        self, ctx: AgentCallbackContext
    ) -> None:
        """Called before a tool is executed."""
        pass

    async def after_tool_call(
        self, ctx: AgentCallbackContext
    ) -> None:
        """Called after a tool execution completes.

        When redacting or rewriting tool output, note that ``ctx.inputs.tool_msg``
        holds the model-facing payload. Modifying ``ctx.inputs.tool_result`` alone
        does not update ``ctx.inputs.tool_msg.content``; use
        ``ctx.inputs.rewrite_tool_result(...)`` or update both fields explicitly.
        """
        pass

    async def on_tool_exception(
        self, ctx: AgentCallbackContext
    ) -> None:
        """Called when tool execution raises."""
        pass

    async def before_task_iteration(
        self, ctx: AgentCallbackContext
    ) -> None:
        """Called before each task-loop iteration."""
        pass

    async def after_task_iteration(
        self, ctx: AgentCallbackContext
    ) -> None:
        """Called after each task-loop iteration."""
        pass

    def get_callbacks(
        self,
    ) -> Dict[AgentCallbackEvent, AgentCallback]:
        """Extract overridden hook methods.

        Returns:
            Dict mapping event to the bound method,
            only for methods actually overridden by
            the subclass.
        """
        callbacks: Dict[
            AgentCallbackEvent, AgentCallback
        ] = {}
        for event, method_name in EVENT_METHOD_MAP.items():
            method = getattr(self, method_name, None)
            if method and not self._is_base_method(
                method_name
            ):
                callbacks[event] = method
        return callbacks

    def _is_base_method(self, method_name: str) -> bool:
        """Check if method is the base AgentRail no-op."""
        method = getattr(
            self.__class__, method_name, None
        )
        base_method = getattr(
            AgentRail, method_name, None
        )
        return method is base_method


# ================================================================
# @rail Decorator
# ================================================================
class _NonRetryableRailError(RuntimeError):
    """A local failure that cannot be retried by the Rail exception hooks."""


def rail(
    before: Optional[AgentCallbackEvent] = None,
    after: Optional[AgentCallbackEvent] = None,
    on_exception: Optional[AgentCallbackEvent] = None,
):
    """Decorator to fire lifecycle events around a method.

    Args:
        before: Event fired before the method body
        after: Event fired in finally (always runs)
        on_exception: Event fired when an exception occurs

    Usage::

        @rail(
            before=AgentCallbackEvent.BEFORE_MODEL_CALL,
            after=AgentCallbackEvent.AFTER_MODEL_CALL,
            on_exception=AgentCallbackEvent.ON_MODEL_EXCEPTION,
        )
        async def _do_model_call(self, ctx):
            ...
    """
    def decorator(fn):
        @wraps(fn)
        async def wrapper(self, ctx, *args, **kwargs):
            max_attempts = kwargs.pop("_rail_max_attempts", None)
            if max_attempts is not None and (type(max_attempts) is not int or max_attempts < 1):
                raise ValueError("_rail_max_attempts must be a positive integer")
            ctx.invoke_start_time = time.monotonic()
            attempt = 0
            while True:
                # Drop stale requests from previous attempts.
                ctx.consume_retry_request()
                ctx.retry_attempt = attempt
                ctx.exception = None
                exc_to_raise = None
                will_retry = False
                try:
                    if before:
                        await ctx.fire(before)
                    # If a before hook requested force_finish, skip the method body.
                    if ctx.has_force_finish_request:
                        ff = ctx.consume_force_finish()
                        return ff.result if ff is not None else None
                    return await fn(self, ctx, *args, **kwargs)
                except Exception as e:
                    exc_to_raise = e
                    ctx.exception = e
                    if isinstance(e, AgentInterrupt):
                        # A pause for user or client input is control flow, not a
                        # failure: no on_exception, no retry. ``after`` still runs
                        # with ``ctx.is_paused`` set.
                        raise
                    # Record this failed attempt so the final error message
                    # can tell the LLM how many retries happened and why.
                    ctx.retry_history.append(
                        RetryRecord(
                            attempt_index=attempt,
                            exception_type=type(e).__name__,
                            exception_message=str(e),
                            timestamp=time.monotonic(),
                        )
                    )
                    if isinstance(e, _NonRetryableRailError):
                        raise
                    if on_exception:
                        try:
                            await ctx.fire(on_exception)
                        except Exception as callback_exc:
                            logger.error(
                                f"{on_exception.value} callback error "
                                f"(masking original "
                                f"{type(exc_to_raise).__name__}): {callback_exc}",
                                exc_info=True
                            )

                    if ctx.has_force_finish_request:
                        ff = ctx.consume_force_finish()
                        exc_to_raise = None
                        return ff.result if ff is not None else {}

                    retry_request = ctx.consume_retry_request()
                    if not retry_request or (max_attempts is not None and attempt + 1 >= max_attempts):
                        raise

                    if retry_request.delay_seconds > 0:
                        await asyncio.sleep(
                            retry_request.delay_seconds
                        )
                    exc_to_raise = None
                    will_retry = True
                    attempt += 1
                finally:
                    # 跳过 after 回调当：
                    # 1. 函数被 asyncio.CancelledError 中断时；
                    # 2. tool call 即将进入重试时（避免 on_tool_exception 写入的
                    #    中间态 tool_result 被 after 回调当作最终结果消费）。
                    # model call 重试时不跳过 —— after_model_call 契约要求每次
                    # model 调用后（含失败+即将重试）都触发，CancellationRail
                    # 等回调依赖此做取消检测。
                    # CancelledError 是 BaseException 不是 Exception（Python 3.9+），
                    # 会跳过上面的 except 块直接进入 finally。
                    is_cancelled = isinstance(
                        sys.exc_info()[1] if sys.exc_info()[1] is not None else None,
                        asyncio.CancelledError,
                    )
                    skip_after = will_retry and after is AgentCallbackEvent.AFTER_TOOL_CALL
                    if after and not is_cancelled and not skip_after:
                        try:
                            await ctx.fire(after)
                        except Exception as callback_exc:
                            if exc_to_raise is not None:
                                logger.error(
                                    f"{after.value} callback error "
                                    f"(masking original "
                                    f"{type(exc_to_raise).__name__}): {callback_exc}",
                                    exc_info=True
                                )
                            else:
                                raise
        events = (before, after, on_exception)
        wrapper.rail_events = events
        return wrapper
    return decorator
