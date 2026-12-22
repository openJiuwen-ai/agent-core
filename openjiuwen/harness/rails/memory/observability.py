# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Native spans owned by the external memory rail, independent of plugin opt-in."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from uuid import uuid4

from opentelemetry import context as otel_context
from opentelemetry import trace

from openjiuwen.extensions.observability.semconv import (
    GEN_AI_OPERATION_NAME,
    GEN_AI_TOOL_CALL_ID,
    GEN_AI_TOOL_NAME,
    OJ_AGENT_MODE,
    OJ_REQUEST_ID,
    OJ_SESSION_ID,
)
from openjiuwen.extensions.observability.span_context import (
    MEMORY_TRACER_NAME,
    bind_request_root,
    get_bound_root_span,
    get_current_request_id,
    get_current_tool_span,
)

_OPERATION_ID = "jiuwen.memory.operation_id"
_OUTCOME = "jiuwen.memory.outcome"
_ATTEMPT = "jiuwen.memory.attempt"


def get_tracer(name: str):
    from openjiuwen.extensions.observability.setup import get_tracer as get_runtime_tracer

    return get_runtime_tracer(name)


def operation_context(request_id: str | None = None) -> tuple[trace.Span | None, str]:
    root = get_bound_root_span()
    if root is not None and request_id is not None:
        # Cold recall can start before the caller has replaced an inherited root.
        try:
            if root.attributes.get(OJ_REQUEST_ID) != request_id:
                root = None
        except Exception:  # noqa: BLE001
            root = None
    return root, uuid4().hex if root is not None else ""


def _is_recording(span: trace.Span | None) -> bool:
    try:
        return span is not None and span.is_recording()
    except Exception:  # noqa: BLE001
        return False


def _request_attributes(root: trace.Span) -> dict[str, str]:
    with suppress(Exception):
        attrs = root.attributes
        return {
            OJ_SESSION_ID: attrs.get(OJ_SESSION_ID, ""),
            OJ_REQUEST_ID: attrs.get(OJ_REQUEST_ID) or get_current_request_id(),
            OJ_AGENT_MODE: attrs.get(OJ_AGENT_MODE, ""),
        }
    return {}


@contextmanager
def activate(span: trace.Span | None) -> Iterator[None]:
    with ExitStack() as stack:
        if _is_recording(span):
            try:
                stack.enter_context(
                    trace.use_span(span, end_on_exit=False, record_exception=False, set_status_on_exception=False)
                )
            except Exception:  # noqa: BLE001
                span = None
        else:
            span = None
        if span is None:
            with suppress(Exception):
                stack.enter_context(bind_request_root(None))
            with suppress(Exception):
                token = otel_context.attach(trace.set_span_in_context(trace.INVALID_SPAN))
                stack.callback(otel_context.detach, token)
        yield


def tool_span(name: str, call_id: str | None) -> trace.Span | None:
    """Match the SDK invocation ID, not just the name of the newest open tool."""
    with suppress(Exception):
        root = get_bound_root_span()
        span = get_current_tool_span()
        if not call_id or root is None or span is None or not span.is_recording():
            return None
        attrs = span.attributes
        root_attrs = _request_attributes(root)
        if (
            span.get_span_context().trace_id == root.get_span_context().trace_id
            and attrs.get(GEN_AI_TOOL_NAME) == name
            and getattr(span, "otel_tool_call_id", attrs.get(GEN_AI_TOOL_CALL_ID)) == call_id
            and (not attrs.get(OJ_REQUEST_ID) or attrs[OJ_REQUEST_ID] == root_attrs.get(OJ_REQUEST_ID))
        ):
            for key, value in root_attrs.items():
                if value and not attrs.get(key):
                    span.set_attribute(key, value)
            return span
    return None


def tool_call(name: str, call_id: str | None):
    return activate(tool_span(name, call_id))


def root_event(root: trace.Span | None, name: str, operation_id: str, fields: dict | None = None) -> None:
    with suppress(Exception):
        if _is_recording(root):
            root.add_event(name, {_OPERATION_ID: operation_id, **(fields or {})})


def _start(name: str, root: trace.Span | None, operation_id: str) -> trace.Span | None:
    with suppress(Exception):
        context = root.get_span_context() if root is not None else None
        if context is None or not context.is_valid:
            return None
        attrs = _request_attributes(root)
        attrs[_OPERATION_ID] = operation_id
        attrs[_OUTCOME] = "returned"
        if name == "search_memory":
            attrs[GEN_AI_OPERATION_NAME] = name
        span = get_tracer(MEMORY_TRACER_NAME).start_span(
            name,
            context=trace.set_span_in_context(root),
            attributes=attrs,
        )
        if span.is_recording():
            return span
    return None


def _end(span: trace.Span | None, outcome: str | None) -> None:
    if span is None:
        return
    with suppress(Exception):
        if outcome is not None:
            span.set_attribute(_OUTCOME, outcome)
        if span.attributes.get(_OUTCOME, "returned") != "returned":
            span.set_status(trace.StatusCode.ERROR)
    with suppress(Exception):
        span.end()


@contextmanager
def operation(name: str, root: trace.Span | None, operation_id: str) -> Iterator[trace.Span | None]:
    span = _start(name, root, operation_id)
    outcome = None
    try:
        with activate(span):
            yield span
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    except Exception:
        outcome = "error"
        raise
    finally:
        _end(span, outcome)


@contextmanager
def attempt(span: trace.Span | None, number: int) -> Iterator[None]:
    start = time.monotonic()
    outcome = "returned"
    try:
        yield
    except TimeoutError:
        outcome = "timeout"
        raise
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    except Exception:
        outcome = "error"
        raise
    finally:
        if span is not None:
            with suppress(Exception):
                span.set_attribute(_OUTCOME, outcome)
                span.add_event(
                    _ATTEMPT,
                    {
                        "jiuwen.memory.attempt.number": number,
                        "jiuwen.memory.duration_ms": (time.monotonic() - start) * 1000,
                        _OUTCOME: outcome,
                    },
                )
