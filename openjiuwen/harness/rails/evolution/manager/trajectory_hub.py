# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SharedTrajectoryHub: single-subscription dual-view trajectory store and feature extractor."""

from __future__ import annotations

import json
import threading
import uuid
from collections import OrderedDict
from collections.abc import Callable
from copy import deepcopy
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Any, Mapping

from openjiuwen.agent_evolving.trajectory.messages import (
    DEFAULT_EVOLUTION_MESSAGE_FIELDS,
    trajectory_to_messages,
)
from openjiuwen.agent_evolving.trajectory.model import Trajectory
from openjiuwen.agent_evolving.trajectory.schema import TRAJECTORY_ID
from openjiuwen.agent_evolving.trajectory.spans import iter_payload_spans, span_attributes
from openjiuwen.agent_evolving.trajectory.team import span_category
from openjiuwen.agent_evolving.trajectory.windows import OnlineTrajectoryWindow
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, RunKind
from openjiuwen.extensions.observability import semconv as observability_semconv
from openjiuwen.harness.rails.evolution.manager.types import (
    FrozenTrajectorySnapshot,
    TrajectoryViewKind,
    TurnSignalSummary,
)

_READ_ONLY_TOOL_NAMES = frozenset(
    {
        "read",
        "read_file",
        "read_file_stream",
        "grep",
        "glob",
        "list_files",
        "search_files",
        "ttse_consult",
    }
)
_SHELL_TOOL_NAMES = frozenset(
    {
        "bash",
        "shell",
        "execute_command",
        "run_command",
        "code_execute",
    }
)


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _extract_run_kind(ctx: AgentCallbackContext) -> str:
    inputs = getattr(ctx, "inputs", None)
    for method_name, label in (("is_heartbeat", "heartbeat"), ("is_cron", "cron")):
        method = getattr(inputs, method_name, None)
        if callable(method) and method():
            return label

    extra = getattr(ctx, "extra", {}) or {}
    run_kind = getattr(inputs, "run_kind", None)
    if run_kind is None:
        run_kind = extra.get("run_kind")
    if isinstance(run_kind, RunKind):
        return run_kind.value
    value = str(getattr(run_kind, "value", run_kind) or "").strip().lower()
    if value:
        return value

    conversation_id = getattr(inputs, "conversation_id", None)
    if isinstance(conversation_id, str):
        lowered = conversation_id.lower()
        if lowered.startswith("heartbeat"):
            return "heartbeat"
        if lowered.startswith("cron"):
            return "cron"
    return ""


def _is_follow_up_context(ctx: AgentCallbackContext) -> bool:
    extra = getattr(ctx, "extra", {}) or {}
    if bool(extra.get("is_follow_up", False)):
        return True
    inputs = getattr(ctx, "inputs", None)
    return bool(getattr(inputs, "is_follow_up", False))


def _extract_assistant_output(ctx: AgentCallbackContext) -> str:
    inputs = getattr(ctx, "inputs", None)
    result = getattr(inputs, "result", None)
    if result is None:
        return ""
    if not isinstance(result, dict):
        return str(result).strip() if result else ""

    for key in ("output", "message", "content", "text", "response"):
        value = result.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, dict):
            content = value.get("content")
            if isinstance(content, str) and content.strip():
                return content.strip()
    return ""


def _span_tool_name(span: Mapping[str, Any], attrs: Mapping[str, Any]) -> str:
    raw = attrs.get(observability_semconv.GEN_AI_TOOL_NAME) or attrs.get("tool.name") or span.get("name") or ""
    name = str(raw).strip().lower()
    if name.startswith("tool."):
        name = name[5:]
    return name


def _is_tool_span_failure(span: Mapping[str, Any]) -> bool:
    status = span.get("status")
    if isinstance(status, Mapping):
        code = status.get("code")
        if code in (2, "2", "ERROR", "STATUS_CODE_ERROR"):
            return True
    attrs = span_attributes(span)
    for key in ("error", "error.type", "exception.type", "exception.message"):
        if attrs.get(key):
            return True

    tool_name = _span_tool_name(span, attrs)
    # Read-only inspection tools often return file/log text containing words like
    # "traceback" or '"success": false'; never treat their plain content as execution failure.
    if tool_name in _READ_ONLY_TOOL_NAMES:
        return False

    result_text = attrs.get(observability_semconv.GEN_AI_TOOL_CALL_RESULT)
    if not isinstance(result_text, str) or not result_text:
        return False

    stripped = result_text.lstrip()
    if stripped.startswith("{"):
        try:
            parsed = json.loads(stripped)
        except Exception:  # noqa: BLE001
            parsed = None
        if isinstance(parsed, dict):
            if parsed.get("success") is False or parsed.get("ok") is False:
                return True
            if parsed.get("is_error") is True:
                return True
            return False

    if tool_name in _SHELL_TOOL_NAMES:
        lowered = result_text.lower()
        if "command exited with code" in lowered and "command exited with code 0" not in lowered:
            return True
        if "traceback (most recent call last)" in lowered:
            return True
    return False


class SharedTrajectoryHub:
    """Shared dual-view trajectory store fed by UnifiedEvolutionRail's single subscription.

    Maintains both:
    - ``SESSION_WINDOW``: persistent cross-invoke clean window per scope_key.
    - ``INVOKE_LOCAL``: per-invoke clean window reset at every ``on_before_invoke``.
    """

    def __init__(
        self,
        *,
        max_trajectory_spans: int | None = 200,
        max_sessions: int = 256,
        on_evict: Callable[[str], None] | None = None,
    ) -> None:
        self._max_trajectory_spans = max_trajectory_spans
        self._max_sessions = max(1, int(max_sessions))
        self._on_evict = on_evict
        self._lock = threading.RLock()
        self._session_lru: OrderedDict[str, None] = OrderedDict()
        self._scopes_by_session: dict[str, set[tuple[str, ...]]] = {}
        self._session_windows: dict[tuple[str, ...], OnlineTrajectoryWindow] = {}
        self._invoke_windows: dict[tuple[str, ...], OnlineTrajectoryWindow] = {}
        self._latest_metadata: dict[tuple[str, ...], dict[str, Any]] = {}
        self._session_turn_counts: dict[str, int] = {}
        self._last_check_turn: dict[str, int] = {}
        self._invoke_silent_dispatched: dict[str, set[str]] = {}
        self._invoke_skills_touched: dict[str, list[str]] = {}
        self._invoke_tool_failures: dict[str, bool] = {}
        self._invoke_tool_calls: dict[str, int] = {}

    @staticmethod
    def _session_id_from_scope_key(scope_key: tuple[str, ...], metadata: Mapping[str, Any] | None = None) -> str:
        if metadata:
            sid = str(metadata.get("session_id") or "").strip()
            if sid:
                return sid
        if len(scope_key) >= 2 and scope_key[0] == "agent":
            return str(scope_key[1] or "")
        if len(scope_key) >= 3 and scope_key[0] == "team":
            return str(scope_key[2] or "")
        return ""

    def _touch_session_locked(
        self,
        session_id: str,
        *,
        scope_key: tuple[str, ...] | None = None,
    ) -> None:
        if session_id:
            self._session_lru[session_id] = None
            self._session_lru.move_to_end(session_id)
            if scope_key is not None:
                self._scopes_by_session.setdefault(session_id, set()).add(scope_key)
            while len(self._session_lru) > self._max_sessions:
                oldest_sid, _ = self._session_lru.popitem(last=False)
                self._evict_session_locked(oldest_sid)
                if self._on_evict is not None:
                    try:
                        self._on_evict(oldest_sid)
                    except Exception:  # noqa: BLE001
                        pass

    def _evict_session_locked(self, session_id: str) -> None:
        self._session_lru.pop(session_id, None)
        scopes = self._scopes_by_session.pop(session_id, set())
        for scope_key in scopes:
            self._session_windows.pop(scope_key, None)
            self._invoke_windows.pop(scope_key, None)
            self._latest_metadata.pop(scope_key, None)
        for key in [k for k in self._session_windows if self._session_id_from_scope_key(k) == session_id]:
            self._session_windows.pop(key, None)
            self._invoke_windows.pop(key, None)
            self._latest_metadata.pop(key, None)
        self._session_turn_counts.pop(session_id, None)
        self._last_check_turn.pop(session_id, None)
        self._invoke_silent_dispatched.pop(session_id, None)
        self._invoke_skills_touched.pop(session_id, None)
        self._invoke_tool_failures.pop(session_id, None)
        self._invoke_tool_calls.pop(session_id, None)

    def evict_session(self, session_id: str) -> None:
        """Evict all trajectory windows and per-session tracking state for ``session_id``."""
        if not session_id:
            return
        with self._lock:
            self._evict_session_locked(session_id)

    def on_before_invoke(self, scope_key: tuple[str, ...], *, session_id: str) -> None:
        """Reset invoke-local trajectory window and per-invoke tracking state."""
        with self._lock:
            self._touch_session_locked(session_id, scope_key=scope_key)
            self._invoke_windows.pop(scope_key, None)
            self._invoke_silent_dispatched[session_id] = set()
            self._invoke_skills_touched[session_id] = []
            self._invoke_tool_failures[session_id] = False
            self._invoke_tool_calls[session_id] = 0

    def merge_increment(
        self,
        scope_key: tuple[str, ...],
        increment: Trajectory,
        metadata: Mapping[str, Any],
    ) -> tuple[Trajectory, Trajectory]:
        """Merge a clean increment into both session and invoke windows.

        Returns:
            ``(session_snapshot, invoke_snapshot)``.
        """
        meta_copy = dict(metadata)
        if not meta_copy.get(TRAJECTORY_ID):
            meta_copy[TRAJECTORY_ID] = str(uuid.uuid4())
        session_id = self._session_id_from_scope_key(scope_key, meta_copy)
        with self._lock:
            if session_id:
                self._touch_session_locked(session_id, scope_key=scope_key)
            session_window = self._session_windows.get(scope_key) or OnlineTrajectoryWindow()
            updated_session = session_window.updated(increment, self._max_trajectory_spans)
            self._session_windows[scope_key] = updated_session

            invoke_window = self._invoke_windows.get(scope_key) or OnlineTrajectoryWindow()
            updated_invoke = invoke_window.updated(increment, self._max_trajectory_spans)
            self._invoke_windows[scope_key] = updated_invoke
            self._latest_metadata[scope_key] = meta_copy

        return (
            updated_session.snapshot(meta_copy),
            updated_invoke.snapshot(meta_copy),
        )

    def record_tool_event(
        self,
        *,
        session_id: str,
        tool_name: str,
        failed: bool = False,
        skill_name: str | None = None,
    ) -> None:
        """Record lightweight per-invoke tool metrics during after_tool_call."""
        with self._lock:
            self._touch_session_locked(session_id)
            self._invoke_tool_calls[session_id] = self._invoke_tool_calls.get(session_id, 0) + 1
            if failed:
                self._invoke_tool_failures[session_id] = True
            if skill_name:
                touched = self._invoke_skills_touched.setdefault(session_id, [])
                if skill_name not in touched:
                    touched.append(skill_name)
        del tool_name

    def mark_silent_dispatched(self, session_id: str, module_id: str) -> None:
        """Mark that a SILENT_EXECUTE module was dispatched during the active invoke."""
        with self._lock:
            self._touch_session_locked(session_id)
            self._invoke_silent_dispatched.setdefault(session_id, set()).add(module_id)

    def get_invoke_silent_dispatched(self, session_id: str) -> frozenset[str]:
        """Return the set of module IDs silently dispatched during the active invoke."""
        with self._lock:
            return frozenset(self._invoke_silent_dispatched.get(session_id, ()))

    def mark_check_completed(self, session_id: str, *, turn_index: int | None = None) -> None:
        """Advance the session's unified-check watermark to the current turn."""
        with self._lock:
            self._touch_session_locked(session_id)
            current = turn_index if turn_index is not None else self._session_turn_counts.get(session_id, 0)
            self._last_check_turn[session_id] = current

    def get_view(
        self,
        scope_key: tuple[str, ...],
        view_kind: TrajectoryViewKind = TrajectoryViewKind.SESSION_WINDOW,
        *,
        metadata: Mapping[str, Any] | None = None,
    ) -> Trajectory | None:
        """Return a detached Trajectory snapshot for the requested view granularity."""
        with self._lock:
            windows = (
                self._invoke_windows
                if view_kind == TrajectoryViewKind.INVOKE_LOCAL
                else self._session_windows
            )
            window = windows.get(scope_key)
            if window is None or getattr(window, "_payload", None) is None:
                return None
            resolved_meta = dict(metadata) if metadata is not None else dict(self._latest_metadata.get(scope_key, {}))
            if not resolved_meta.get(TRAJECTORY_ID):
                resolved_meta[TRAJECTORY_ID] = str(uuid.uuid4())
        return window.snapshot(resolved_meta)

    def freeze_snapshot(
        self,
        scope_key: tuple[str, ...],
        *,
        session_id: str,
        view_kind: TrajectoryViewKind = TrajectoryViewKind.INVOKE_LOCAL,
        metadata: Mapping[str, Any] | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> FrozenTrajectorySnapshot | None:
        """Freeze an immutable trajectory + messages snapshot safe for background tasks."""
        trajectory = self.get_view(scope_key, view_kind, metadata=metadata)
        if trajectory is None:
            return None
        projected = trajectory_to_messages(
            trajectory,
            fields=DEFAULT_EVOLUTION_MESSAGE_FIELDS,
            invoke_local=(view_kind == TrajectoryViewKind.INVOKE_LOCAL),
        )
        frozen_messages = tuple(deepcopy(msg) for msg in projected)
        return FrozenTrajectorySnapshot(
            snapshot_id=f"snap_{uuid.uuid4().hex[:12]}",
            session_id=session_id,
            view_kind=view_kind,
            trajectory=trajectory,
            messages=frozen_messages,
            created_at_iso=_utcnow_iso(),
            extra=MappingProxyType(dict(extra or {})),
        )

    def extract_turn_summary(
        self,
        ctx: AgentCallbackContext,
        *,
        scope_key: tuple[str, ...],
        session_id: str,
        session_trajectory: Trajectory | None = None,
        invoke_trajectory: Trajectory | None = None,
    ) -> TurnSignalSummary:
        """Extract objective turn features once for UnifiedTriggerGate and all modules."""
        run_kind = _extract_run_kind(ctx)
        is_follow_up = _is_follow_up_context(ctx)
        is_user_turn = not is_follow_up and run_kind not in {"background", "heartbeat", "cron"}

        resolved_session_traj = session_trajectory or self.get_view(scope_key, TrajectoryViewKind.SESSION_WINDOW)
        resolved_invoke_traj = invoke_trajectory or self.get_view(scope_key, TrajectoryViewKind.INVOKE_LOCAL)

        span_tool_calls = 0
        span_failure = False
        if resolved_invoke_traj is not None:
            for span in iter_payload_spans(resolved_invoke_traj.copy_compact_payload()):
                if span_category(span) != "tool":
                    continue
                span_tool_calls += 1
                if _is_tool_span_failure(span):
                    span_failure = True

        with self._lock:
            if session_id:
                self._touch_session_locked(session_id, scope_key=scope_key)
            if is_user_turn:
                turn_index = self._session_turn_counts.get(session_id, 0) + 1
                self._session_turn_counts[session_id] = turn_index
            else:
                turn_index = self._session_turn_counts.get(session_id, 0)
            last_checked = self._last_check_turn.get(session_id, 0)
            turns_since_last_check = max(0, turn_index - last_checked)
            dispatched = frozenset(self._invoke_silent_dispatched.get(session_id, ()))
            skills_touched = tuple(self._invoke_skills_touched.get(session_id, ()))
            recorded_calls = self._invoke_tool_calls.get(session_id, 0)
            recorded_failure = self._invoke_tool_failures.get(session_id, False)

        return TurnSignalSummary(
            session_id=session_id,
            scope_key=scope_key,
            turn_index=turn_index,
            turns_since_last_check=turns_since_last_check,
            is_follow_up=is_follow_up,
            run_kind=run_kind,
            invoke_tool_calls=max(span_tool_calls, recorded_calls),
            has_execution_failure=span_failure or recorded_failure,
            skill_tools_used=skills_touched,
            silent_dispatched_modules=dispatched,
            assistant_output=_extract_assistant_output(ctx),
            invoke_trajectory=resolved_invoke_traj,
            session_trajectory=resolved_session_traj,
        )

    def clear(self) -> None:
        """Release all in-memory windows and session counters."""
        with self._lock:
            self._session_lru.clear()
            self._scopes_by_session.clear()
            self._session_windows.clear()
            self._invoke_windows.clear()
            self._latest_metadata.clear()
            self._session_turn_counts.clear()
            self._last_check_turn.clear()
            self._invoke_silent_dispatched.clear()
            self._invoke_skills_touched.clear()
            self._invoke_tool_failures.clear()
            self._invoke_tool_calls.clear()


__all__ = ["SharedTrajectoryHub"]
