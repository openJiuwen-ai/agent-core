# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Team-facing root-span facade over shared observability state."""

from __future__ import annotations

import threading
from collections.abc import Mapping
from typing import Any

from opentelemetry.trace import Span

from openjiuwen.core.common.logging import team_logger
from openjiuwen.extensions.observability.semconv import (
    AT_TEAM_ID,
    AT_TEAM_NAME,
    ENDUSER_ID,
    GEN_AI_CONVERSATION_ID,
    OJ_AGENT_MODE,
    OJ_GATEWAY_REQUEST_ID,
    OJ_REQUEST_ID,
    OJ_RUN_ID,
)
from openjiuwen.extensions.observability.span_context import (
    ActiveSpanTracker,
    LlmSpanState,
    cascade_close_children,
    clear_ambient_root_span,
    clear_current_session_id,
    clear_root_span,
    close_current_agent_span,
    flush_child_spans,
    get_active_span_tracker,
    get_current_agent_span,
    get_current_llm_span,
    get_current_session_id,
    get_current_tool_span,
    get_bound_root_span,
    get_root_span,
    get_session_root_span,
    pop_any_tool_span,
    pop_current_llm_span,
    pop_tool_span,
    push_tool_span,
    reset_state,
    set_active_span_tracker,
    set_ambient_root_span,
    set_current_agent_span,
    set_current_session_id,
    set_root_span,
)


def _resolve_team_session_id(session_id: str | None = None) -> str:
    """Return the Team session a root lookup is scoped to, or "" when none is known.

    An explicit *session_id* wins; otherwise the Team runtime's own session
    ContextVar, then the observability session published around execution.
    """
    if session_id:
        return str(session_id)
    from openjiuwen.agent_teams.context import get_session_id

    return get_session_id() or get_current_session_id() or ""


SESSION_MESSAGING_ROUTE_EXTRA_KEY = "jiuwenswarm.session_messaging_route.v1"


def resolve_team_request_identity(run_context: Any) -> tuple[str, str, str]:
    """Return ``(session_id, request_id, user_id)`` from a Team run context.

    The host carries the request identity of the current user turn in the
    session messaging route. Missing or malformed context resolves to empty
    strings so callers never stamp a previous turn's identity on a new root.
    """
    if run_context is None:
        return "", "", ""
    if isinstance(run_context, Mapping):
        raw_extra = run_context.get("extra")
        extra = raw_extra if isinstance(raw_extra, Mapping) else run_context
    else:
        extra = getattr(run_context, "extra", None)
    if not isinstance(extra, Mapping):
        return "", "", ""
    route = extra.get(SESSION_MESSAGING_ROUTE_EXTRA_KEY)
    if not isinstance(route, Mapping):
        return "", "", ""

    def _text(key: str) -> str:
        value = route.get(key)
        return str(value).strip() if value is not None else ""

    return _text("session_id"), _text("request_id"), _text("user_id")


_active_team_routes: dict[tuple[str, str], tuple[str, str]] = {}
_active_team_routes_lock = threading.Lock()


def set_active_team_route(
    team_name: str,
    session_id: str,
    request_id: str,
    user_id: str = "",
) -> None:
    """Remember the serving request route for member rounds without one."""
    key = (str(team_name or ""), str(session_id or ""))
    if not key[0] or not key[1]:
        return
    request_id = str(request_id or "").strip()
    user_id = str(user_id or "").strip()
    with _active_team_routes_lock:
        if request_id or user_id:
            _active_team_routes[key] = (request_id, user_id)
        else:
            _active_team_routes.pop(key, None)


def get_active_team_route(team_name: str, session_id: str) -> tuple[str, str]:
    """Return the latest serving route bound to a live Team root, if any."""
    key = (str(team_name or ""), str(session_id or ""))
    if not key[0] or not key[1]:
        return "", ""
    root = get_session_root_span(key[1])
    root_team = str((root.attributes or {}).get(AT_TEAM_ID) or "") if root is not None else ""
    if root is None or root_team not in ("", key[0]):
        clear_active_team_route(*key)
        return "", ""
    with _active_team_routes_lock:
        return _active_team_routes.get(key, ("", ""))


def clear_active_team_route(team_name: str = "", session_id: str = "") -> None:
    """Forget the serving route for one Team session, or all when unset."""
    with _active_team_routes_lock:
        if team_name and session_id:
            _active_team_routes.pop((str(team_name), str(session_id)), None)
        elif session_id:
            for key in [k for k in _active_team_routes if k[1] == str(session_id)]:
                _active_team_routes.pop(key, None)
        elif team_name:
            for key in [k for k in _active_team_routes if k[0] == str(team_name)]:
                _active_team_routes.pop(key, None)
        else:
            _active_team_routes.clear()


def _clear_team_route_for_span(span: Span | None) -> None:
    """Forget the serving route owned by a Team root that is being removed."""
    if span is None:
        return
    attributes = getattr(span, "attributes", None) or {}
    team_name = str(attributes.get(AT_TEAM_ID) or "")
    session_id = str(attributes.get(GEN_AI_CONVERSATION_ID) or "")
    if team_name and session_id:
        clear_active_team_route(team_name, session_id)


def _isolated_span_context() -> Any:
    from opentelemetry import context as otel_context

    return otel_context.Context()


def get_team_span(team_name: str | None = None, *, session_id: str | None = None) -> Span | None:
    """Resolve the Team root of the calling session, never another session's.

    A Team root is looked up by its own session only. Without a session in
    reach, only a root bound to the current execution context answers; the
    process-wide fallbacks are never consulted, because the one live root in
    the process may belong to a concurrent session of another mode (for
    example a single-agent run) and adopting it silently drops this Team's
    whole trace.

    Args:
        team_name: Historical parameter, unused; roots are keyed by session.
        session_id: Session the Team runs in; defaults to the ambient one.

    Returns:
        The session's recording Team root, or None.
    """
    del team_name
    sid = _resolve_team_session_id(session_id)
    if sid:
        return get_session_root_span(sid)
    return get_bound_root_span()


def set_team_span(span: Span, team_name: str | None = None) -> None:
    """Bind the Team root without using its display name as a session key."""
    del team_name
    set_root_span(span)


def clear_team_span() -> None:
    span = get_bound_root_span()
    clear_root_span()
    _clear_team_route_for_span(span)


def get_or_create_team_span(
    team_name: str,
    tracer,
    *,
    session_id: str | None = None,
    run_context: Any = None,
    isolated: bool = False,
) -> Span | None:
    """Return the team's root span, creating and registering it when absent.

    Args:
        team_name: The team the root stands for.
        tracer: Tracer to open the root with.
        session_id: The session the root belongs to. A caller that knows it
            states it here; the context vars are only a fallback, and an
            unregistered root is invisible to a teammate running in a task
            of its own.
        run_context: Request-local context of the user turn this root serves;
            its session messaging route supplies the external request and
            user identity stamped on the root.
        isolated: Open the root without inheriting the ambient trace context.
            Used by background paths whose task context may still carry an
            earlier request's traceparent.
    """
    if not team_name:
        return None
    session_id = _resolve_team_session_id(session_id)
    route_session_id, request_id, user_id = resolve_team_request_identity(run_context)
    if not session_id:
        session_id = route_session_id
    # Only this session's own root is reused: a root bound in this context for
    # a different session is not ours to extend.
    span = get_session_root_span(session_id) if session_id else get_bound_root_span()
    if span is not None:
        return span

    from opentelemetry.trace import SpanKind

    start_context = _isolated_span_context() if isolated else None
    span = tracer.start_span(
        name=f"team.{team_name}",
        kind=SpanKind.SERVER,
        context=start_context,
    )
    span.set_attribute(AT_TEAM_NAME, team_name)
    span.set_attribute(OJ_AGENT_MODE, "team")
    span.set_attribute(AT_TEAM_ID, team_name)
    if session_id:
        span.set_attribute(GEN_AI_CONVERSATION_ID, session_id)
    if request_id:
        span.set_attribute(OJ_GATEWAY_REQUEST_ID, request_id)
        span.set_attribute(OJ_REQUEST_ID, request_id)
        span.set_attribute(OJ_RUN_ID, request_id)
    if user_id:
        span.set_attribute(ENDUSER_ID, user_id)
    if session_id:
        set_active_team_route(team_name, session_id, request_id, user_id)
    # Registered under the session, not only in this task's ContextVar: an
    # in-process teammate runs in a task of its own and looks the root up by
    # the session its callback carries. Left unregistered, that lookup finds
    # nothing and the teammate's whole round goes unrecorded.
    set_root_span(span, session_id=session_id or None)
    team_logger.info(
        "otel: get_or_create_team_span CREATE new team span team_name={} "
        "trace_id={:032x} span_id={:016x}",
        team_name,
        span.context.trace_id,
        span.context.span_id,
    )
    return span


def remove_team_span(team_name: str | None = None) -> Span | None:
    """Remove and return the Team root span without ending it."""
    del team_name
    span = get_bound_root_span()
    clear_root_span(expected_span=span)
    _clear_team_route_for_span(span)
    return span


def close_team_agent_spans(team_name: str = "") -> None:
    """Compatibility facade for closing the current agent's child spans."""
    del team_name
    close_current_agent_span()


def finalize_trace(
    team_name: str,
    *,
    session_id: str | None = None,
    expected_span: Span | None = None,
) -> Span | None:
    """Close the Team root and flush only its trace's child spans.

    Resolution prefers the session-scoped root (explicit, contextual or the
    shared session registry) so a turn finalized from another task still ends
    the root it opened, instead of leaving it recording and unexported.
    """
    from opentelemetry.trace import Status, StatusCode

    resolved_sid = _resolve_team_session_id(session_id)
    team_span = expected_span
    if team_span is None and resolved_sid:
        try:
            team_span = get_session_root_span(resolved_sid)
        except ValueError:
            team_span = None
    if team_span is None:
        team_span = get_bound_root_span()
    if team_span is not None:
        attributes = getattr(team_span, "attributes", None) or {}
        root_team = attributes.get(AT_TEAM_ID)
        if root_team and root_team != team_name:
            team_logger.warning(
                "finalize_trace ignored: session={} root belongs to team={}, not {}",
                resolved_sid,
                root_team,
                team_name,
            )
            return None
    trace_id = getattr(getattr(team_span, "context", None), "trace_id", None)
    if team_span is not None and team_span.is_recording():
        team_span.set_status(Status(StatusCode.OK))
        team_span.end()
    if team_span is not None:
        clear_root_span(
            session_id=resolved_sid or None,
            expected_span=team_span,
        )
        if resolved_sid:
            # Also drop any alias registration of the same ended root.
            clear_root_span(expected_span=team_span)
    flush_child_spans(trace_id=trace_id)
    if resolved_sid:
        clear_active_team_route(team_name, resolved_sid)
    _clear_team_route_for_span(team_span)
    return team_span


# Preserve the historical Team names while keeping the implementation in the
# extension-owned generic state module.
set_ambient_team_span = set_ambient_root_span
clear_ambient_team_span = clear_ambient_root_span


def reset_all() -> None:
    """Reset shared observability state and Team routing caches."""
    reset_state()
    clear_active_team_route()


__all__ = [
    "ActiveSpanTracker",
    "LlmSpanState",
    "SESSION_MESSAGING_ROUTE_EXTRA_KEY",
    "cascade_close_children",
    "clear_active_team_route",
    "clear_ambient_team_span",
    "clear_current_session_id",
    "clear_root_span",
    "clear_team_span",
    "close_team_agent_spans",
    "finalize_trace",
    "flush_child_spans",
    "get_active_span_tracker",
    "get_active_team_route",
    "get_current_agent_span",
    "get_current_llm_span",
    "get_current_session_id",
    "get_current_tool_span",
    "get_bound_root_span",
    "get_or_create_team_span",
    "get_root_span",
    "get_session_root_span",
    "get_team_span",
    "pop_any_tool_span",
    "pop_current_llm_span",
    "pop_tool_span",
    "push_tool_span",
    "remove_team_span",
    "reset_all",
    "resolve_team_request_identity",
    "set_active_span_tracker",
    "set_active_team_route",
    "set_ambient_team_span",
    "set_current_agent_span",
    "set_current_session_id",
    "set_root_span",
    "set_team_span",
]
