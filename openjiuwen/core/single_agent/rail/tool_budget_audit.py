# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Lightweight ToolBudgetAuditRail for openjiuwen.core.single_agent.rail.

Provides a zero-external-dependency, headless ``AgentRail`` that enforces:
- Static tool allowlist / denylist policy (``allowed_tools`` / ``denied_tools``),
- Per-invocation total tool-call budget (``max_total_calls``) and per-tool call
  limits (``per_tool_limits``),
- Deterministic secret/credential redaction on audit summaries (and optionally
  in-place on string tool results),
- Structured, JSON-serializable tool execution audit trail exposed via both
  ``get_report()`` and ``ctx.extra[config.extra_key]``.
"""

from __future__ import annotations

import contextvars
import json
import re
import time
from dataclasses import asdict, dataclass, field
from typing import (
    Any,
    Dict,
    Iterable,
    List,
    Optional,
    Pattern,
    Sequence,
    Set,
    Tuple,
    Union,
)

from openjiuwen.core.single_agent.rail.base import (
    AgentCallbackContext,
    AgentRail,
    ToolCallInputs,
)

DEFAULT_SECRET_PATTERNS: Tuple[Pattern[str], ...] = (
    re.compile(r"(?i)\b(bearer\s+)([A-Za-z0-9._\-+/=]{8,})"),
    re.compile(
        r"\b(?:"
        r"sk[-]ant[-][A-Za-z0-9_\-]{10,}|"
        r"sk[-][A-Za-z0-9_\-]{16,}|"
        r"gh[pousr]_[A-Za-z0-9]{16,}|"
        r"AKIA[0-9A-Z]{16}"
        r")\b"
    ),
    re.compile(
        r"(?i)"
        r"((?:api[_-]?key|access[_-]?token|auth[_-]?token|"
        r"secret[_-]?key|password)\s*[=:]\s*['\"]?)"
        r"([^\s'\",;}{]{6,})"
    ),
)


def _compile_patterns(
    patterns: Iterable[Union[str, Pattern[str]]],
) -> Tuple[Pattern[str], ...]:
    compiled: List[Pattern[str]] = []
    for item in patterns:
        if isinstance(item, re.Pattern):
            compiled.append(item)
        elif isinstance(item, str) and item:
            compiled.append(re.compile(item))
    return tuple(compiled)


@dataclass(frozen=True)
class ToolAuditEntry:
    """Immutable audit record for a single tool invocation attempt."""

    seq: int
    tool_name: str
    status: str  # "ok" | "blocked" | "error"
    reason: str
    args_summary: str
    result_summary: str
    elapsed_ms: float
    react_iteration: int = 0

    def to_dict(self) -> Dict[str, Any]:
        """Convert this audit entry to a JSON-serializable dictionary."""
        return asdict(self)


@dataclass
class _InvocationState:
    """Per-invocation counters, entries, and in-flight tool frames."""

    total_calls: int = 0
    blocked_calls: int = 0
    error_calls: int = 0
    per_tool_counts: Dict[str, int] = field(default_factory=dict)
    entries: List[ToolAuditEntry] = field(default_factory=list)
    active_calls: Dict[Tuple[Any, ...], Dict[str, Any]] = field(default_factory=dict)


@dataclass
class ToolBudgetAuditConfig:
    """Configuration for :class:`ToolBudgetAuditRail`.

    Custom ``redact_patterns`` contract:
    - Patterns with 0 or 1 capture group replace the entire match with
      ``redaction_placeholder`` so secrets captured in a single group are
      never leaked.
    - Patterns with 2 or more capture groups preserve ``match.group(1)`` as
      a non-secret prefix/label and replace the remainder of the match with
      ``redaction_placeholder`` (for example ``r"(?i)(token\\s*=\\s*)(\\S+)"``
      becomes ``"token=[REDACTED]"``).
    """

    allowed_tools: Optional[Iterable[str]] = None
    denied_tools: Iterable[str] = field(default_factory=tuple)
    max_total_calls: Optional[int] = None
    per_tool_limits: Dict[str, int] = field(default_factory=dict)
    redact_literals: Iterable[str] = field(default_factory=tuple)
    redact_patterns: Iterable[Union[str, Pattern[str]]] = field(default_factory=lambda: DEFAULT_SECRET_PATTERNS)
    redact_tool_result: bool = False
    redaction_placeholder: str = "[REDACTED]"
    summary_max_chars: int = 200
    reset_on_invoke: bool = True
    extra_key: str = "tool_budget_audit"
    priority: int = 90

    def __post_init__(self) -> None:
        if self.max_total_calls is not None and int(self.max_total_calls) < 1:
            raise ValueError("max_total_calls must be >= 1 when specified")
        for tool_name, limit in self.per_tool_limits.items():
            if int(limit) < 1:
                raise ValueError(f"per_tool_limits[{tool_name!r}] must be >= 1")
        if int(self.summary_max_chars) < 16:
            raise ValueError("summary_max_chars must be >= 16")


class ToolBudgetAuditRail(AgentRail):
    """Generic AgentRail for tool policy, call-budget caps, and redacted auditing.

    Designed for headless ``ReActAgent`` / ``BaseAgent`` workflows that need
    deterministic tool governance without interactive interrupt UI dependencies.
    Supports parallel tool execution and isolated concurrent invocations when
    ``reset_on_invoke=True``.
    """

    priority: int = 90

    def __init__(self, config: Optional[ToolBudgetAuditConfig] = None) -> None:
        super().__init__()
        self.config = config or ToolBudgetAuditConfig()
        self.priority = int(self.config.priority)
        self._allowed_tools: Optional[Set[str]] = (
            {str(name) for name in self.config.allowed_tools} if self.config.allowed_tools is not None else None
        )
        self._denied_tools: Set[str] = {str(name) for name in self.config.denied_tools}
        self._max_total_calls: Optional[int] = (
            int(self.config.max_total_calls) if self.config.max_total_calls is not None else None
        )
        self._per_tool_limits: Dict[str, int] = {str(k): int(v) for k, v in self.config.per_tool_limits.items()}
        self._redact_literals: Tuple[str, ...] = tuple(
            sorted(
                {s for s in (str(x).strip() for x in self.config.redact_literals) if s},
                key=len,
                reverse=True,
            )
        )
        self._redact_patterns: Tuple[Pattern[str], ...] = _compile_patterns(self.config.redact_patterns)
        self._default_state: _InvocationState = _InvocationState()
        self._last_state: _InvocationState = self._default_state
        self._state_var: contextvars.ContextVar[Optional[_InvocationState]] = contextvars.ContextVar(
            f"tool_budget_audit_state_{id(self)}",
            default=None,
        )

    def _get_state(self) -> _InvocationState:
        state = self._state_var.get()
        if state is None:
            return self._default_state
        return state

    @staticmethod
    def _call_key(ctx: AgentCallbackContext) -> Tuple[Any, ...]:
        inputs = ctx.inputs
        tool_call = getattr(inputs, "tool_call", None)
        call_id = None
        if isinstance(tool_call, dict):
            call_id = tool_call.get("id")
        elif tool_call is not None:
            call_id = getattr(tool_call, "id", None)
        if call_id is not None and str(call_id):
            return ("tool_call_id", str(call_id), id(ctx))
        return ("ctx_inputs", id(ctx), id(inputs))

    def reset(self) -> None:
        """Reset per-invocation counters and audit entries."""
        self._default_state = _InvocationState()
        self._last_state = self._default_state
        self._state_var.set(None)

    def redact_text(self, text: str) -> str:
        """Redact configured literals and credential patterns from *text*.

        For ``redact_patterns``, regexes with 0 or 1 capture group have their
        entire match replaced by ``redaction_placeholder``; regexes with 2 or
        more capture groups preserve ``match.group(1)`` (the non-secret prefix)
        and replace the rest of the match with ``redaction_placeholder``.
        """
        if not text:
            return text
        placeholder = self.config.redaction_placeholder
        cleaned = text
        for literal in self._redact_literals:
            if literal in cleaned:
                cleaned = cleaned.replace(literal, placeholder)

        def _replace(match: re.Match[str]) -> str:
            if match.lastindex and match.lastindex >= 2:
                return f"{match.group(1)}{placeholder}"
            return placeholder

        for pattern in self._redact_patterns:
            cleaned = pattern.sub(_replace, cleaned)
        return cleaned

    def _redact_message_content(self, content: Any) -> Tuple[Any, bool]:
        if isinstance(content, str):
            redacted = self.redact_text(content)
            return redacted, redacted != content
        if isinstance(content, list):
            changed = False
            updated_items: List[Any] = []
            for item in content:
                if isinstance(item, str):
                    new_item = self.redact_text(item)
                    changed = changed or new_item != item
                    updated_items.append(new_item)
                elif isinstance(item, dict) and isinstance(item.get("text"), str):
                    new_text = self.redact_text(item["text"])
                    if new_text != item["text"]:
                        changed = True
                        new_dict = dict(item)
                        new_dict["text"] = new_text
                        updated_items.append(new_dict)
                    else:
                        updated_items.append(item)
                else:
                    updated_items.append(item)
            return (updated_items if changed else content), changed
        return content, False

    def _redact_tool_message(self, ctx: AgentCallbackContext) -> None:
        if not isinstance(ctx.inputs, ToolCallInputs):
            return
        tool_msg = ctx.inputs.tool_msg
        if tool_msg is None:
            return
        if isinstance(tool_msg, dict):
            redacted_content, changed = self._redact_message_content(tool_msg.get("content"))
            if changed:
                updated_msg = dict(tool_msg)
                updated_msg["content"] = redacted_content
                ctx.inputs.tool_msg = updated_msg
            return
        raw_content = getattr(tool_msg, "content", None)
        redacted_content, changed = self._redact_message_content(raw_content)
        if not changed:
            return
        model_copy = getattr(tool_msg, "model_copy", None)
        if callable(model_copy):
            ctx.inputs.tool_msg = model_copy(update={"content": redacted_content})
        else:
            setattr(tool_msg, "content", redacted_content)

    def _summarize(self, value: Any) -> str:
        if value is None:
            return ""
        try:
            raw = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            raw = str(value)
        cleaned = " ".join(self.redact_text(raw).split())
        limit = int(self.config.summary_max_chars)
        if len(cleaned) <= limit:
            return cleaned
        return cleaned[: limit - 3] + "..."

    def _check_policy(
        self,
        tool_name: str,
        state: _InvocationState,
    ) -> Optional[Tuple[str, str]]:
        if tool_name in self._denied_tools:
            return (
                "tool_denied",
                f"Tool '{tool_name}' is blocked by denied_tools policy.",
            )
        if self._allowed_tools is not None and tool_name not in self._allowed_tools:
            return (
                "tool_not_allowed",
                f"Tool '{tool_name}' is not in the configured allowed_tools policy.",
            )
        tool_limit = self._per_tool_limits.get(tool_name)
        if tool_limit is not None and state.per_tool_counts.get(tool_name, 0) >= tool_limit:
            return (
                "per_tool_budget_exceeded",
                f"Tool '{tool_name}' exceeded its per-tool call limit ({tool_limit}).",
            )
        if self._max_total_calls is not None and state.total_calls >= self._max_total_calls:
            return (
                "total_budget_exceeded",
                f"Total tool-call budget ({self._max_total_calls}) has been reached.",
            )
        return None

    def _report_from_state(self, state: _InvocationState) -> Dict[str, Any]:
        return {
            "rail": "ToolBudgetAuditRail",
            "total_calls": state.total_calls,
            "max_total_calls": self._max_total_calls,
            "blocked_calls": state.blocked_calls,
            "error_calls": state.error_calls,
            "per_tool_counts": dict(state.per_tool_counts),
            "per_tool_limits": dict(self._per_tool_limits),
            "entries": [entry.to_dict() for entry in state.entries],
        }

    def _sync_extra(self, ctx: AgentCallbackContext, state: _InvocationState) -> None:
        if isinstance(ctx.extra, dict):
            ctx.extra[self.config.extra_key] = self._report_from_state(state)

    async def before_invoke(self, ctx: AgentCallbackContext) -> None:
        """Initialize invocation-scoped audit state and publish report snapshot."""
        if self.config.reset_on_invoke:
            state = _InvocationState()
        else:
            state = self._default_state
        self._state_var.set(state)
        self._last_state = state
        self._sync_extra(ctx, state)

    async def before_tool_call(self, ctx: AgentCallbackContext) -> None:
        """Enforce tool policy and budgets before executing a tool call."""
        state = self._get_state()
        self._last_state = state
        inputs = (
            ctx.inputs
            if isinstance(ctx.inputs, ToolCallInputs)
            else ToolCallInputs(
                tool_name=str(getattr(ctx.inputs, "tool_name", "")),
                tool_args=getattr(ctx.inputs, "tool_args", None),
                react_iteration=int(getattr(ctx.inputs, "react_iteration", 0) or 0),
            )
        )
        tool_name = str(inputs.tool_name or "")
        args_summary = self._summarize(inputs.tool_args)
        violation = self._check_policy(tool_name, state)
        if violation is not None:
            reason_code, message = violation
            state.blocked_calls += 1
            state.entries.append(
                ToolAuditEntry(
                    seq=len(state.entries) + 1,
                    tool_name=tool_name,
                    status="blocked",
                    reason=reason_code,
                    args_summary=args_summary,
                    result_summary=message,
                    elapsed_ms=0.0,
                    react_iteration=int(inputs.react_iteration or 0),
                )
            )
            self._sync_extra(ctx, state)
            ctx.request_force_finish(
                {
                    "output": message,
                    "blocked_by_rail": True,
                    "rail": "ToolBudgetAuditRail",
                    "reason": reason_code,
                    "tool_name": tool_name,
                }
            )
            return

        state.total_calls += 1
        state.per_tool_counts[tool_name] = state.per_tool_counts.get(tool_name, 0) + 1
        call_key = self._call_key(ctx)
        state.active_calls[call_key] = {
            "tool_name": tool_name,
            "args_summary": args_summary,
            "started_at": time.perf_counter(),
            "react_iteration": int(inputs.react_iteration or 0),
        }
        self._sync_extra(ctx, state)

    async def on_tool_exception(self, ctx: AgentCallbackContext) -> None:
        """Audit a failed tool invocation and release its in-flight frame."""
        state = self._get_state()
        call_key = self._call_key(ctx)
        active = state.active_calls.pop(call_key, None)
        if active is None:
            return
        elapsed_ms = round((time.perf_counter() - active["started_at"]) * 1000.0, 2)
        exc = ctx.exception
        exc_type = type(exc).__name__ if exc is not None else "ToolException"
        exc_summary = self._summarize(str(exc) if exc is not None else "")
        state.error_calls += 1
        state.entries.append(
            ToolAuditEntry(
                seq=len(state.entries) + 1,
                tool_name=active["tool_name"],
                status="error",
                reason=exc_type,
                args_summary=active["args_summary"],
                result_summary=exc_summary,
                elapsed_ms=elapsed_ms,
                react_iteration=active["react_iteration"],
            )
        )
        self._sync_extra(ctx, state)

    async def after_tool_call(self, ctx: AgentCallbackContext) -> None:
        """Audit a completed tool call and optionally redact string results."""
        state = self._get_state()
        call_key = self._call_key(ctx)
        active = state.active_calls.pop(call_key, None)
        if active is None:
            # Call was blocked in before_tool_call or already finalized by
            # on_tool_exception (force_finish skips body while @rail's finally
            # block still fires AFTER_TOOL_CALL).
            return
        elapsed_ms = round((time.perf_counter() - active["started_at"]) * 1000.0, 2)
        raw_result = getattr(ctx.inputs, "tool_result", None)
        if self.config.redact_tool_result:
            if isinstance(raw_result, str):
                redacted = self.redact_text(raw_result)
                if isinstance(ctx.inputs, ToolCallInputs):
                    ctx.inputs.tool_result = redacted
                raw_result = redacted
            self._redact_tool_message(ctx)
        state.entries.append(
            ToolAuditEntry(
                seq=len(state.entries) + 1,
                tool_name=active["tool_name"],
                status="ok",
                reason="completed",
                args_summary=active["args_summary"],
                result_summary=self._summarize(raw_result),
                elapsed_ms=elapsed_ms,
                react_iteration=active["react_iteration"],
            )
        )
        self._sync_extra(ctx, state)

    async def after_invoke(self, ctx: AgentCallbackContext) -> None:
        """Finalize invocation audit snapshot and clear any orphaned frames."""
        state = self._get_state()
        state.active_calls.clear()
        self._last_state = state
        self._sync_extra(ctx, state)
        self._state_var.set(None)

    def get_report(self) -> Dict[str, Any]:
        """Return a JSON-serializable snapshot of tool budget usage and audit records."""
        state = self._state_var.get() or self._last_state
        return self._report_from_state(state)

    def get_entries(self) -> Sequence[ToolAuditEntry]:
        """Return a tuple copy of chronological :class:`ToolAuditEntry` items."""
        state = self._state_var.get() or self._last_state
        return tuple(state.entries)
