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

from openjiuwen.extensions.observability.request_context import current_request, use_request
from openjiuwen.extensions.observability.semconv import (
    GEN_AI_OPERATION_NAME,
    GEN_AI_TOOL_CALL_ID,
    GEN_AI_TOOL_NAME,
    OJ_REQUEST_ID,
)
from openjiuwen.extensions.observability.span_context import MEMORY_TRACER_NAME, get_current_tool_span

_OPERATION_ID = "jiuwen.memory.operation_id"
_OUTCOME = "jiuwen.memory.outcome"


def get_tracer(name: str):
    # Exporters are optional for installations without tracing.
    from openjiuwen.extensions.observability.setup import get_tracer as get_runtime_tracer

    return get_runtime_tracer(name)


def _is_recording(span: trace.Span | None) -> bool:
    """Only a live operation may become the plugin's current span."""
    try:
        return span is not None and span.is_recording()
    except Exception:  # noqa: BLE001 - a third-party span may already be disposed
        return False


@contextmanager
def activate(span: trace.Span | None) -> Iterator[None]:
    """Never let an unobserved plugin call write to an inherited outer operation."""
    with ExitStack() as stack:
        if _is_recording(span):
            try:
                stack.enter_context(
                    trace.use_span(
                        span,
                        end_on_exit=False,
                        record_exception=False,
                        set_status_on_exception=False,
                    )
                )
            except Exception:  # noqa: BLE001 - only activation can fail here
                span = None
        else:
            span = None
        if span is None:
            # Mask both identities for this scope only: the request snapshot and
            # the native current span. The stack restores the outer binding when
            # the plugin returns, and the business call still runs exactly once.
            with suppress(Exception):
                stack.enter_context(use_request(None))
            with suppress(Exception):
                token = otel_context.attach(trace.set_span_in_context(trace.INVALID_SPAN))
                stack.callback(otel_context.detach, token)
        yield


def tool_span(name: str, call_id: str | None) -> trace.Span | None:
    """Match the SDK invocation ID, not just the name of the newest open tool."""
    with suppress(Exception):
        request = current_request()
        span = get_current_tool_span()
        if not call_id or request is None or span is None or not span.is_recording():
            return None
        attrs = span.attributes
        if (
            span.get_span_context().trace_id == request.root_context.trace_id
            and attrs.get(GEN_AI_TOOL_NAME) == name
            and getattr(span, "otel_tool_call_id", attrs.get(GEN_AI_TOOL_CALL_ID)) == call_id
            and (not attrs.get(OJ_REQUEST_ID) or attrs[OJ_REQUEST_ID] == request.request_id)
        ):
            # Team tool callbacks can omit the host mode and request ID. Only
            # enrich after matching the invocation; preserve team-specific IDs.
            for key, value in request.attributes().items():
                if value and not attrs.get(key):
                    span.set_attribute(key, value)
            return span
    return None


class MemoryOperation:
    """Capture ownership when scheduling. Start the clock only inside the task."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.request = current_request()
        self.operation_id = uuid4().hex if self.request is not None else ""
        self.span = None
        self.outcome = "returned"

    def root_event(self, name: str, fields: dict | None = None) -> None:
        with suppress(Exception):
            root = self.request.live_root() if self.request is not None else None
            if root is not None:
                root.add_event(name, {_OPERATION_ID: self.operation_id, **(fields or {})})

    def _start(self) -> trace.Span | None:
        with suppress(Exception):
            if self.request is None or not self.request.root_context.is_valid:
                return None
            attrs = self.request.attributes()
            attrs[_OPERATION_ID] = self.operation_id
            if self.name == "search_memory":
                attrs[GEN_AI_OPERATION_NAME] = self.name
            parent = trace.NonRecordingSpan(self.request.root_context)
            span = get_tracer(MEMORY_TRACER_NAME).start_span(
                self.name,
                context=trace.set_span_in_context(parent),
                attributes=attrs,
            )
            if span.is_recording():
                return span
        return None

    @contextmanager
    def run(self) -> Iterator[None]:
        self.span = self._start()
        try:
            with use_request(self.request), activate(self.span):
                yield
        except asyncio.CancelledError:
            self.outcome = "cancelled"
            raise
        except Exception:
            self.outcome = "error"
            raise
        finally:
            if self.span is not None:
                with suppress(Exception):
                    self.span.set_attribute(_OUTCOME, self.outcome)
                    if self.outcome != "returned":
                        self.span.set_status(trace.StatusCode.ERROR)
                with suppress(Exception):
                    self.span.end()

    @contextmanager
    def attempt(self, number: int) -> Iterator[None]:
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
            self.outcome = outcome
            if self.span is not None:
                with suppress(Exception):
                    self.span.add_event(
                        "jiuwen.memory.attempt",
                        {
                            "jiuwen.memory.attempt.number": number,
                            "jiuwen.memory.duration_ms": (time.monotonic() - start) * 1000,
                            _OUTCOME: outcome,
                        },
                    )
