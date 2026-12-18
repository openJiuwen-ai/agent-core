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

from dataclasses import asdict, dataclass, field
import json
import re
import time
from typing import Any, Dict, Iterable, List, Optional, Pattern, Sequence, Set, Tuple, Union

from openjiuwen.core.single_agent.rail.base import (
    AgentCallbackContext,
    AgentRail,
    ToolCallInputs,
)

DEFAULT_SECRET_PATTERNS: Tuple[Pattern[str], ...] = (
    re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._\-+/=]{8,}"),
    re.compile(r"\b(?:sk[-]ant[-][A-Za-z0-9_\-]{10,}|sk[-][A-Za-z0-9_\-]{16,}|gh[pousr]_[A-Za-z0-9]{16,}|AKIA[0-9A-Z]{16})\b"),
    re.compile(r"(?i)((?:api[_-]?key|access[_-]?token|auth[_-]?token|secret[_-]?key|password)\s*[=:]\s*['\"]?)([^\s'\",;}{]{6,})"),
)


def _compile_patterns(patterns: Iterable[Union[str, Pattern[str]]]) -> Tuple[Pattern[str], ...]:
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
        return asdict(self)


@dataclass
class ToolBudgetAuditConfig:
    """Configuration for :class:`ToolBudgetAuditRail`."""

    allowed_tools: Optional[Iterable[str]] = None
    denied_tools: Iterable[str] = field(default_factory=tuple)
    max_total_calls: Optional[int] = None
    per_tool_limits: Dict[str, int] = field(default_factory=dict)
    redact_literals: Iterable[str] = field(default_factory=tuple)
    redact_patterns: Iterable[Union[str, Pattern[str]]] = field(
        default_factory=lambda: DEFAULT_SECRET_PATTERNS
    )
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
    """Generic AgentRail for tool policy enforcement, call-budget caps, and secret-redacted auditing.

    Designed for headless ``ReActAgent`` / ``BaseAgent`` workflows that need
    deterministic tool governance without interactive interrupt UI dependencies.
    """

    priority: int = 90

    def __init__(self, config: Optional[ToolBudgetAuditConfig] = None) -> None:
        super().__init__()
        self.config = config or ToolBudgetAuditConfig()
        self.priority = int(self.config.priority)
        self._allowed_tools: Optional[Set[str]] = (
            {str(name) for name in self.config.allowed_tools}
            if self.config.allowed_tools is not None
            else None
        )
        self._denied_tools: Set[str] = {str(name) for name in self.config.denied_tools}
        self._max_total_calls: Optional[int] = (
            int(self.config.max_total_calls) if self.config.max_total_calls is not None else None
        )
        self._per_tool_limits: Dict[str, int] = {
            str(k): int(v) for k, v in self.config.per_tool_limits.items()
        }
        self._redact_literals: Tuple[str, ...] = tuple(
            sorted(
                {s for s in (str(x).strip() for x in self.config.redact_literals) if s},
                key=len,
                reverse=True,
            )
        )
        self._redact_patterns: Tuple[Pattern[str], ...] = _compile_patterns(
            self.config.redact_patterns
        )
        self._total_calls: int = 0
        self._blocked_calls: int = 0
        self._error_calls: int = 0
        self._per_tool_counts: Dict[str, int] = {}
        self._entries: List[ToolAuditEntry] = []
        self._active_calls: List[Dict[str, Any]] = []

    def reset(self) -> None:
        """Reset per-invocation counters and audit entries."""
        self._total_calls = 0
        self._blocked_calls = 0
        self._error_calls = 0
        self._per_tool_counts.clear()
        self._entries.clear()
        self._active_calls.clear()

    def redact_text(self, text: str) -> str:
        """Redact configured literals and credential patterns from *text*."""
        if not text:
            return text
        placeholder = self.config.redaction_placeholder
        cleaned = text
        for literal in self._redact_literals:
            if literal in cleaned:
                cleaned = cleaned.replace(literal, placeholder)
        for pattern in self._redact_patterns:
            def _replace(match: re.Match[str]) -> str:
                if match.lastindex and match.lastindex >= 2:
                    return f"{match.group(1)}{placeholder}"
                if match.lastindex == 1:
                    return f"{match.group(1)} {placeholder}"
                return placeholder

            cleaned = pattern.sub(_replace, cleaned)
        return cleaned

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

    def _check_policy(self, tool_name: str) -> Optional[Tuple[str, str]]:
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
        if tool_limit is not None and self._per_tool_counts.get(tool_name, 0) >= tool_limit:
            return (
                "per_tool_budget_exceeded",
                f"Tool '{tool_name}' exceeded its per-tool call limit ({tool_limit}).",
            )
        if self._max_total_calls is not None and self._total_calls >= self._max_total_calls:
            return (
                "total_budget_exceeded",
                f"Total tool-call budget ({self._max_total_calls}) has been reached.",
            )
        return None

    def _sync_extra(self, ctx: AgentCallbackContext) -> None:
        if isinstance(ctx.extra, dict):
            ctx.extra[self.config.extra_key] = self.get_report()

    async def before_invoke(self, ctx: AgentCallbackContext) -> None:
        if self.config.reset_on_invoke:
            self.reset()
        self._sync_extra(ctx)

    async def before_tool_call(self, ctx: AgentCallbackContext) -> None:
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
        violation = self._check_policy(tool_name)
        if violation is not None:
            reason_code, message = violation
            self._blocked_calls += 1
            self._entries.append(
                ToolAuditEntry(
                    seq=len(self._entries) + 1,
                    tool_name=tool_name,
                    status="blocked",
                    reason=reason_code,
                    args_summary=args_summary,
                    result_summary=message,
                    elapsed_ms=0.0,
                    react_iteration=int(inputs.react_iteration or 0),
                )
            )
            self._sync_extra(ctx)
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

        self._total_calls += 1
        self._per_tool_counts[tool_name] = self._per_tool_counts.get(tool_name, 0) + 1
        self._active_calls.append(
            {
                "tool_name": tool_name,
                "args_summary": args_summary,
                "started_at": time.perf_counter(),
                "react_iteration": int(inputs.react_iteration or 0),
                "errored": False,
            }
        )
        self._sync_extra(ctx)

    async def on_tool_exception(self, ctx: AgentCallbackContext) -> None:
        if not self._active_calls:
            return
        active = self._active_calls[-1]
        active["errored"] = True
        elapsed_ms = round((time.perf_counter() - active["started_at"]) * 1000.0, 2)
        exc = ctx.exception
        exc_type = type(exc).__name__ if exc is not None else "ToolException"
        exc_summary = self._summarize(str(exc) if exc is not None else "")
        self._error_calls += 1
        self._entries.append(
            ToolAuditEntry(
                seq=len(self._entries) + 1,
                tool_name=active["tool_name"],
                status="error",
                reason=exc_type,
                args_summary=active["args_summary"],
                result_summary=exc_summary,
                elapsed_ms=elapsed_ms,
                react_iteration=active["react_iteration"],
            )
        )
        self._sync_extra(ctx)

    async def after_tool_call(self, ctx: AgentCallbackContext) -> None:
        if not self._active_calls:
            # Call was blocked in before_tool_call (force_finish skips body but
            # @rail's finally block still fires AFTER_TOOL_CALL).
            return
        active = self._active_calls.pop()
        if active.get("errored"):
            return
        elapsed_ms = round((time.perf_counter() - active["started_at"]) * 1000.0, 2)
        raw_result = getattr(ctx.inputs, "tool_result", None)
        if self.config.redact_tool_result and isinstance(raw_result, str):
            redacted = self.redact_text(raw_result)
            if isinstance(ctx.inputs, ToolCallInputs):
                ctx.inputs.tool_result = redacted
            raw_result = redacted
        self._entries.append(
            ToolAuditEntry(
                seq=len(self._entries) + 1,
                tool_name=active["tool_name"],
                status="ok",
                reason="completed",
                args_summary=active["args_summary"],
                result_summary=self._summarize(raw_result),
                elapsed_ms=elapsed_ms,
                react_iteration=active["react_iteration"],
            )
        )
        self._sync_extra(ctx)

    async def after_invoke(self, ctx: AgentCallbackContext) -> None:
        self._sync_extra(ctx)

    def get_report(self) -> Dict[str, Any]:
        """Return a JSON-serializable snapshot of tool budget usage and audit records."""
        return {
            "rail": "ToolBudgetAuditRail",
            "total_calls": self._total_calls,
            "max_total_calls": self._max_total_calls,
            "blocked_calls": self._blocked_calls,
            "error_calls": self._error_calls,
            "per_tool_counts": dict(self._per_tool_counts),
            "per_tool_limits": dict(self._per_tool_limits),
            "entries": [entry.to_dict() for entry in self._entries],
        }

    def get_entries(self) -> Sequence[ToolAuditEntry]:
        """Return a tuple copy of chronological :class:`ToolAuditEntry` items."""
        return tuple(self._entries)
