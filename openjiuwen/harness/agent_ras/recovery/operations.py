# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Atomic recovery side effects for stream suppress / flush / steering / terminate.

Prompt text for thinking-loop recovery notices and steering comes from
``robustness_prompt``.
"""
from __future__ import annotations

import json
from typing import Any

from openjiuwen.core.common.logging import logger
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
from openjiuwen.harness.agent_ras.models import Anomaly
from openjiuwen.harness.agent_ras.recovery.robustness_prompt import (
    format_steering,
    recovery_steering_on_abnormal,
    recovery_user_notice_for,
)
from openjiuwen.harness.agent_ras.recovery.state import (
    PendingRecovery,
    SuppressFlushState,
)

LLM_STREAM_TYPES = frozenset({"llm_output", "llm_reasoning"})


def _set_chunk_field(chunk: Any, field: str, content: str) -> None:
    try:
        setattr(chunk, field, content)
    except Exception:
        logger.debug(
            "truncate_chunk_payload: could not set %s",
            field,
            exc_info=True,
        )


def truncate_chunk_payload(
    chunk: Any,
    content: str,
    *,
    chunk_type: str | None = None,
) -> None:
    """In-place truncate stream chunk payload or assistant-message fields."""
    if chunk is None:
        return
    if isinstance(chunk, dict):
        payload = chunk.get("payload")
        if isinstance(payload, dict):
            payload["content"] = content
        return

    payload = getattr(chunk, "payload", None)
    if payload is not None:
        if isinstance(payload, dict):
            payload["content"] = content
        else:
            try:
                setattr(payload, "content", content)
            except Exception:
                logger.debug(
                    "truncate_chunk_payload: could not set payload.content",
                    exc_info=True,
                )
        return

    if chunk_type == "llm_reasoning":
        _set_chunk_field(chunk, "reasoning_content", content)
        return
    if chunk_type == "llm_output":
        _set_chunk_field(chunk, "content", content)
        return

    for field in ("content", "reasoning_content"):
        if getattr(chunk, field, None):
            _set_chunk_field(chunk, field, content)


def truncate_chunk_on_hit(
    chunk: Any,
    chunk_text: str,
    *,
    keep_len: int | None = None,
    chunk_type: str | None = None,
) -> None:
    """Truncate hitting chunk: keep prefix before repeat or clear entirely."""
    if keep_len is not None and keep_len > 0:
        truncate_chunk_payload(
            chunk, chunk_text[:keep_len], chunk_type=chunk_type,
        )
    else:
        truncate_chunk_payload(chunk, "", chunk_type=chunk_type)


def suppress_and_buffer(
    state: SuppressFlushState,
    chunk_type: str,
    text: str,
    chunk: Any,
) -> None:
    """Buffer suppressed text and truncate outgoing chunk payload."""
    state.record_suppressed(chunk_type, text)
    truncate_chunk_payload(chunk, "", chunk_type=chunk_type)


async def flush_suppressed_stream(
    ctx: AgentCallbackContext,
    chunk_type: str,
    content: str,
) -> None:
    """Write buffered suppressed text back to the session stream (normal path)."""
    session = getattr(ctx, "session", None)
    if session is None or not content:
        return
    try:
        from openjiuwen.core.session.stream import OutputSchema

        await session.write_stream(
            OutputSchema(
                type=chunk_type,
                index=0,
                payload={"content": content},
            )
        )
    except Exception:
        logger.warning("flush_suppressed_stream failed", exc_info=True)


async def inject_steering(ctx: AgentCallbackContext, message: str) -> bool:
    """Push a self-correction steering message onto the agent context.

    Applies the standard ``<system-reminder>`` envelope via ``format_steering``.
    Preferred channel is the bound ``steering_queue`` (drained by the main loop
    with a ``[STEERING]`` prefix). When no queue is bound (e.g. HITL ask/resume
    rebuilt the ctx after ``before_invoke``), fall back to writing directly
    into the shared ``ctx.context`` (ModelContext), using the same ``[STEERING]``
    user-message shape the main loop produces.

    Returns True only when the steering message was actually delivered to one
    of those channels, so callers must not claim a recovery that never ran.
    """
    text = format_steering(message or "")
    if not text:
        return False
    try:
        queue = getattr(ctx, "steering_queue", None)
        if queue is not None:
            ctx.push_steering(text)
            logger.info("inject_steering pushed via queue chars=%s", len(text))
            return True

        context = getattr(ctx, "context", None)
        add_messages = getattr(context, "add_messages", None)
        if callable(add_messages):
            from openjiuwen.core.foundation.llm import UserMessage

            await add_messages([UserMessage(content=f"[STEERING] {text}")])
            logger.info("inject_steering pushed via context chars=%s", len(text))
            return True

        logger.warning(
            "inject_steering skipped: no steering_queue nor context chars=%s",
            len(text),
        )
    except Exception:
        logger.error("inject_steering failed", exc_info=True)
    return False


async def emit_user_notice(ctx: AgentCallbackContext, message: str) -> None:
    """Emit a user-visible recovery / warning notice on the session stream.

    ``type="system_notice"`` (not ``"llm_output"``): recovery notices are
    side-channel system information, not assistant content. Emitting them as
    ``llm_output`` made every downstream consumer render them inside the
    assistant's answer body (chat.delta → text), polluting the final answer
    with "⚠️ 检测到思考语义死锁异常..." lines (semantic_deadlock defect).
    The jiuwenswarm adapter maps ``system_notice`` to a ``chat.system_notice``
    control event which relay surfaces as a system_info message; unknown-type
    fallthrough in older adapters drops the frame instead of polluting.
    """
    session = getattr(ctx, "session", None)
    if session is None:
        return
    try:
        from openjiuwen.core.session.stream import OutputSchema

        notice_text = message.strip()
        await session.write_stream(
            OutputSchema(
                type="system_notice",
                index=-1,
                payload={"content": notice_text},
            )
        )
    except Exception:
        logger.warning("emit_user_notice failed", exc_info=True)


async def emit_stream_error(
    ctx: AgentCallbackContext,
    message: str,
    *,
    code: str | None = None,
) -> None:
    """Write an error-typed stream event (critical terminate path)."""
    session = getattr(ctx, "session", None)
    if session is None:
        return
    try:
        from openjiuwen.core.session.stream import OutputSchema

        payload: dict[str, Any] = {"error": message, "message": message}
        if code:
            payload["code"] = code
        await session.write_stream(
            OutputSchema(
                type="error",
                index=0,
                payload=payload,
            )
        )
    except Exception:
        logger.warning("emit_stream_error failed", exc_info=True)


async def terminate(
    ctx: AgentCallbackContext,
    message: str,
    *,
    write_error_stream: bool,
    code: str | None = None,
) -> None:
    """Force-finish the invoke; optionally emit an error stream event first."""
    if write_error_stream:
        await emit_stream_error(ctx, message, code=code)
    result: dict[str, Any] = {"output": message, "result_type": "error"}
    if code:
        result["code"] = code
    try:
        ctx.request_force_finish(result)
    except Exception:
        logger.error("terminate failed", exc_info=True)


def pending_from_anomaly(anomaly: Anomaly) -> PendingRecovery:
    """Alias for ``PendingRecovery.from_anomaly`` (executor / Monitor use)."""
    return PendingRecovery.from_anomaly(anomaly)


async def apply_recovery_normal(
    ctx: AgentCallbackContext,
    suppress: SuppressFlushState,
    pending: PendingRecovery,
    *,
    locale: str = "cn",
) -> None:
    """Normal / fail-open: flush suppressed buffers and stop suppressing."""
    _ = locale
    chunk_type = pending.chunk_type
    suppress.mark_resolved_normal()
    flushed = suppress.flush_suppressed(chunk_type)
    if flushed:
        await flush_suppressed_stream(ctx, chunk_type, flushed)


def _todo_state_brief(ctx: AgentCallbackContext, *, locale: str = "cn") -> str:
    """Compact done/pending lines from the task-planning todo snapshot (④).

    ``TaskPlanningRail`` mirrors todo.json into session state after every
    completed step as ``{"exists": bool, "content": str}``. Rendering the
    confirmed items here lets recovery steering tell the model where the
    task stands, so it continues from progress instead of re-narrating it.
    Returns "" when the snapshot is missing/unreadable (older hosts, no
    task rail) — callers must treat that as "no state section".
    """
    session = getattr(ctx, "session", None)
    get_state = getattr(session, "get_state", None)
    if not callable(get_state):
        return ""
    try:
        from openjiuwen.harness.rails.task_planning_rail import STEP_TODO_SNAPSHOT_KEY

        snapshot = get_state(STEP_TODO_SNAPSHOT_KEY)
    except Exception:
        return ""
    if not isinstance(snapshot, dict) or not snapshot.get("exists"):
        return ""
    content = snapshot.get("content")
    if not isinstance(content, str) or not content.strip():
        return ""
    try:
        data = json.loads(content)
    except Exception:
        return ""
    todos = data.get("todos") if isinstance(data, dict) else data
    if not isinstance(todos, list):
        return ""
    en = locale == "en"
    labels = {
        "completed": "已完成" if not en else "done",
        "in_progress": "进行中" if not en else "in progress",
        "pending": "待办" if not en else "pending",
        "cancelled": "已取消" if not en else "cancelled",
    }
    lines: list[str] = []
    for item in todos:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status") or "pending")
        text = str(
            item.get("content") or item.get("description") or item.get("id") or ""
        ).strip()
        if not text:
            continue
        lines.append(f"- [{labels.get(status, status)}] {text[:80]}")
    return "\n".join(lines[:12])


async def apply_recovery_abnormal(
    ctx: AgentCallbackContext,
    pending: PendingRecovery,
    *,
    locale: str = "cn",
) -> tuple[str, bool]:
    """Abnormal path: inject recovery steering and return ``(notice, applied)``.

    ``applied`` is False when steering could not be delivered; callers must not
    emit the "recovery executed" notice in that case.
    """
    steering = recovery_steering_on_abnormal(
        pending,
        locale=locale,
        todo_summary=_todo_state_brief(ctx, locale=locale),
    )
    logger.info(
        "apply_recovery_abnormal source=%s profile=%s primary_fault=%s "
        "steering_chars=%s",
        pending.source,
        pending.recovery_profile,
        pending.extra.get("primary_fault") or "",
        len(steering),
    )
    applied = await inject_steering(ctx, steering)
    return recovery_user_notice_for(pending, locale=locale), applied
