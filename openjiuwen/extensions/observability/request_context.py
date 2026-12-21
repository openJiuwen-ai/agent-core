# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Request identity for in-process work that can outlive the run span."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from weakref import ReferenceType, ref

from opentelemetry import context as otel_context
from opentelemetry.trace import Span, SpanContext

from openjiuwen.extensions.observability.semconv import OJ_AGENT_MODE, OJ_REQUEST_ID, OJ_SESSION_ID
from openjiuwen.extensions.observability.span_context import (
    bind_root_span_context,
    get_bound_root_span,
    get_current_request_id,
)

REQUEST_KEY = otel_context.create_key("openjiuwen.request")
_UNBOUND = object()


@dataclass(frozen=True)
class RequestSnapshot:
    """Keep the immutable parent identity, never hold an ended root alive."""

    root_context: SpanContext
    request_id: str
    session_id: str
    mode: str
    _root: ReferenceType[Span] | None = field(default=None, repr=False, compare=False)

    @classmethod
    def from_root(cls, root: Span | None) -> RequestSnapshot | None:
        try:
            if root is None or not root.is_recording():
                return None
            context = root.get_span_context()
            if not context.is_valid:
                return None
            attrs = root.attributes
            return cls(
                context,
                attrs.get(OJ_REQUEST_ID) or get_current_request_id(),
                attrs.get(OJ_SESSION_ID, ""),
                attrs.get(OJ_AGENT_MODE, ""),
                ref(root),
            )
        except Exception:  # noqa: BLE001 - optional instrumentation must not block the request
            return None

    def live_root(self) -> Span | None:
        """A reused session ID is never a sufficient match for a late event."""
        root = self._root() if self._root is not None else get_bound_root_span()
        if root is not None and root.is_recording() and root.get_span_context() == self.root_context:
            return root
        return None

    def attributes(self) -> dict[str, str]:
        return {
            OJ_SESSION_ID: self.session_id,
            OJ_REQUEST_ID: self.request_id,
            OJ_AGENT_MODE: self.mode,
        }


def current_request() -> RequestSnapshot | None:
    """An explicit None masks a worker's inherited context, including its root."""
    value = otel_context.get_value(REQUEST_KEY)
    if value is _UNBOUND:
        return None
    if isinstance(value, RequestSnapshot):
        return value
    # Team and standalone SDK callers may only have set a task-local root.
    try:
        return RequestSnapshot.from_root(get_bound_root_span())
    except Exception:  # noqa: BLE001 - a third-party span may already be disposed
        return None


@contextmanager
def use_request(snapshot: RequestSnapshot | None) -> Iterator[None]:
    """Bind for this task only. create_task copies the binding at submission."""
    token = otel_context.attach(otel_context.set_value(REQUEST_KEY, snapshot or _UNBOUND))
    try:
        # Existing tool callbacks resolve their parent through the SDK's live
        # root binding. A resident worker can still hold its first run's root.
        if snapshot is not None and snapshot.session_id and snapshot._root is not None:
            with bind_root_span_context(snapshot._root(), session_id=snapshot.session_id):
                yield
        else:
            yield
    finally:
        otel_context.detach(token)
