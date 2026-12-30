# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Shared OpenTelemetry span state and cleanup primitives."""

from __future__ import annotations

import asyncio
import json
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from copy import deepcopy
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from opentelemetry.sdk.trace import ReadableSpan, SpanProcessor
from opentelemetry.trace import Span

from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.llm.call_scope import get_current_llm_call_id
from openjiuwen.extensions.observability.semconv import (
    DEFAULT_EXECUTION_SUBJECT_ID,
    GEN_AI_CONVERSATION_ID,
    GEN_AI_OPERATION_NAME,
    OJ_EXECUTION_SUBJECT_ID,
    OJ_SPAN_FORCED_CLOSE,
    OJ_SPAN_FORCED_CLOSE_REASON,
    OJ_TRACE_FORCED_CLOSE,
)


def _is_root_span(span: Span, root_span: Span | None) -> bool:
    """Report whether *span* is the trace's root span, which a flush must spare.

    Identity against the resolved root span is the reliable test for a host
    root whose name is chosen by the application.

    Args:
        span: Candidate span from the tracker's active set.
        root_span: Root span resolved for the current context, if any.

    Returns:
        True when the span must be left for its owner to end.
    """
    if root_span is not None and span is root_span:
        return True
    return False


def _is_llm_call(span: Span) -> bool:
    return span.attributes.get(GEN_AI_OPERATION_NAME) in {
        "chat",
        "generate_content",
        "text_completion",
    }


def _is_open_llm_call_of(span: Span, parent_id: int) -> bool:
    """Report whether *span* is a still-open GenAI inference under *parent_id*.

    Args:
        span: Candidate span from the tracker's active set.
        parent_id: Span id of the parent the caller is resolving against.

    Returns:
        True when the span is a recording inference whose parent matches.
    """
    if not _is_llm_call(span) or not span.is_recording():
        return False
    return span.parent is not None and span.parent.span_id == parent_id


def mark_span_forced_close(span: Span, reason: str) -> None:
    """Mark a safety-net child close and immediately surface it on its root.

    Args:
        span: Recording child span ended by a lifecycle safety net.
        reason: Stable machine-readable reason for the forced close.
    """
    span.set_attribute(OJ_SPAN_FORCED_CLOSE, True)
    span.set_attribute(OJ_SPAN_FORCED_CLOSE_REASON, reason)
    root_span = _resolve_root_span()
    if (
        root_span is not None
        and root_span.is_recording()
        and root_span.context.trace_id == span.context.trace_id
    ):
        root_span.set_attribute(OJ_TRACE_FORCED_CLOSE, True)


def _span_key(span: Span | ReadableSpan | None) -> tuple[int, int] | None:
    """The SDK sends a different, read-only span object to on_end."""
    context = getattr(span, "context", None)
    trace_id = getattr(context, "trace_id", None)
    span_id = getattr(context, "span_id", None)
    if not isinstance(trace_id, int) or not isinstance(span_id, int):
        return None
    if trace_id <= 0 or span_id <= 0:
        return None
    return trace_id, span_id


def _safe_log(level: str, message: str, *args: Any) -> None:
    """A broken diagnostic sink must never interrupt span processing."""
    with suppress(Exception):
        getattr(logger, level)(message, *args)


class ActiveSpanTracker(SpanProcessor):
    """SpanProcessor that tracks all active spans for reliable cleanup.

    Strong references keep spans alive across task cancellation. Indexing
    by trace and span ID lets on_end release the original recording span.
    """

    def __init__(self):
        self._spans_by_trace: dict[int, dict[int, Span]] = {}
        # Open llm.call spans indexed by the id of the LLM request that
        # opened them (see ``openjiuwen.core.foundation.llm.call_scope``).
        # This is the correlation the chunk / usage / completion callbacks
        # resolve against, so a request always writes onto its own span.
        self._llm_spans_by_call_id: dict[str, Span] = {}
        self._llm_call_ids_by_span: dict[tuple[int, int], str] = {}
        self._shutdown: bool = False
        self._lock = threading.Lock()
        self._on_start_count = 0
        self._on_end_count = 0

    def _dump_state(self, *, force: bool = False) -> None:
        """Log current tracking state.  Only dumps every 50 starts or when forced."""
        with self._lock:
            if not force and self._on_start_count % 50 != 0:
                return
            trace_count = len(self._spans_by_trace)
            total_spans = sum(map(len, self._spans_by_trace.values()))
            starts, ends = self._on_start_count, self._on_end_count
        _safe_log(
            "debug", "ActiveSpanTracker state: traces={} total_spans={} start_calls={} end_calls={}",
            trace_count, total_spans, starts, ends,
        )

    def on_start(self, span: Span, parent_context: Any = None) -> None:
        try:
            key = _span_key(span)
            if key is None:
                return
            trace_id, span_id = key
            with self._lock:
                if self._shutdown:
                    return
                self._spans_by_trace.setdefault(trace_id, {})[span_id] = span
                self._on_start_count += 1
            self._dump_state()
        except Exception as exc:
            _safe_log("warning", "ActiveSpanTracker.on_start failed: {}", exc)

    def on_end(self, span: ReadableSpan) -> None:
        """Remove properly ended spans so they don't accumulate."""
        try:
            key = _span_key(span)
            if key is None:
                return
            trace_id, span_id = key
            with self._lock:
                trace_spans = self._spans_by_trace.get(trace_id)
                original = None
                if trace_spans is not None:
                    original = trace_spans.pop(span_id, None)
                    if not trace_spans:
                        del self._spans_by_trace[trace_id]
                self._remove_llm_index(key, span, original)
                self._on_end_count += 1
        except Exception as exc:
            if not self._shutdown:
                _safe_log("warning", "ActiveSpanTracker.on_end failed: {}", exc)

    def _remove_llm_index(
        self, key: tuple[int, int], span: Span | ReadableSpan, original: Span | None = None,
    ) -> None:
        """Drop both mappings under the lock, sparing retries that reused the call ID."""
        call_id = self._llm_call_ids_by_span.pop(key, None)
        if not call_id and self._llm_spans_by_call_id:
            state = getattr(span, "otel_llm_state", None) or getattr(original, "otel_llm_state", None)
            call_id = getattr(state, "call_id", None)
        if call_id and _span_key(self._llm_spans_by_call_id.get(call_id)) == key:
            del self._llm_spans_by_call_id[call_id]

    def register_llm_span(self, call_id: str, span: Span) -> None:
        """Index an open llm.call span under the LLM request that opened it.

        Args:
            call_id: Id of the LLM request, from the call scope in effect when
                the span was opened. Empty when the caller reached the callback
                framework without going through ``Model`` — nothing is indexed
                then and lookups fall back to parent matching.
            span: The freshly opened ``llm.call`` span.
        """
        if not call_id or not span.is_recording():
            return
        key = _span_key(span)
        if key is None:
            return
        with self._lock:
            # on_end may have run between the first recording check and this lock.
            if self._shutdown or not span.is_recording():
                return
            previous_key = _span_key(self._llm_spans_by_call_id.get(call_id))
            if previous_key is not None:
                self._llm_call_ids_by_span.pop(previous_key, None)
            previous_id = self._llm_call_ids_by_span.get(key)
            if previous_id is not None:
                self._llm_spans_by_call_id.pop(previous_id, None)
            self._llm_spans_by_call_id[call_id] = span
            self._llm_call_ids_by_span[key] = call_id

    def peek_current_llm_span(self) -> Span | None:
        return self._find_llm_span(pop=False)

    def pop_current_llm_span(self) -> Span | None:
        return self._find_llm_span(pop=True)

    def close_llm_spans_by_parent(self, parent_span_id: int) -> int:
        """End recording llm.call spans whose parent matches *parent_span_id*.

        An llm span reaching this path means its normal close callback did
        not fire. It is explicitly marked as forced-close and retains UNSET
        status rather than being misreported as a successful model call.
        """
        root_span = _resolve_root_span()
        if root_span is None:
            return 0
        trace_id = root_span.context.trace_id

        closed = 0
        with self._lock:
            trace_spans = self._spans_by_trace.get(trace_id, {})
            spans = list(trace_spans.values())
        for span in spans:
            try:
                if not _is_open_llm_call_of(span, parent_span_id):
                    continue
                mark_span_forced_close(span, "missing_llm_terminal_callback")
                span.end()
                closed += 1
                _safe_log(
                    "warning", "ORPHAN LLM span in cascade-close: span_id={:016x} "
                    "parent_span_id={:016x} — close callback did not fire",
                    span.context.span_id, parent_span_id,
                )
            except Exception as exc:
                _safe_log(
                    "warning", "ActiveSpanTracker: failed to cascade-close llm span "
                    "span_id={:016x}: {}",
                    span.context.span_id if hasattr(span, 'context') and span.context else 0,
                    exc,
                )
        return closed

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _resolve_parent_span_id() -> int | None:
        agent_span = _current_agent_span.get()
        if agent_span is not None and agent_span.is_recording():
            return agent_span.context.span_id
        root_span = _resolve_root_span()
        if root_span is not None and root_span.is_recording():
            return root_span.context.span_id
        return None

    def _find_llm_span(self, *, pop: bool) -> Span | None:
        """Find the recording llm.call span the current callback belongs to.

        Resolution is by request identity first: the LLM call scope in effect
        names the request whose callback is firing, and the span it opened is
        indexed under that id.  That is what keeps concurrent requests apart —
        a member's streaming call, another member's call, and a detached
        background request such as the image-modality probe each resolve to
        their own span no matter which task the callback runs in.

        Parent matching is only a fallback, for callers that reach the
        callback framework without a call scope (a model wrapper that does not
        go through ``Model``, or a test triggering the events directly).  It
        answers only when exactly one recording ``llm.call`` span hangs off the
        current agent/root span; an ambiguous or empty match returns None,
        because writing a completion onto someone else's span is worse than
        losing it.

        Args:
            pop: Whether to release the span from the lookup index, marking
                the request as finished.

        Returns:
            The span this callback belongs to, or None when it cannot be
            identified.
        """
        call_id = get_current_llm_call_id()
        if call_id:
            return self._take_llm_span_by_call_id(call_id, pop=pop)
        return self._find_llm_span_by_parent()

    def _take_llm_span_by_call_id(self, call_id: str, *, pop: bool) -> Span | None:
        """Return the span opened by request *call_id*, if it is still open."""
        with self._lock:
            span = self._llm_spans_by_call_id.get(call_id)
            if span is None:
                return None
            recording = span.is_recording()
            if pop or not recording:
                self._llm_spans_by_call_id.pop(call_id, None)
                key = _span_key(span)
                if key is not None:
                    self._llm_call_ids_by_span.pop(key, None)
        return span if recording else None

    def _find_llm_span_by_parent(self) -> Span | None:
        """Return the single recording llm.call span under the current parent.

        Returns:
            The one matching span, or None when the current context has no
            resolvable parent, no candidate, or more than one candidate.
        """
        root_span = _resolve_root_span()
        if root_span is None:
            return None
        parent_id = self._resolve_parent_span_id()
        if parent_id is None:
            return None
        trace_id = root_span.context.trace_id

        with self._lock:
            trace_spans = self._spans_by_trace.get(trace_id, {})
            all_spans = list(trace_spans.values())

        exact = [s for s in all_spans if _is_open_llm_call_of(s, parent_id)]
        if len(exact) == 1:
            return exact[0]
        if len(exact) > 1:
            _safe_log(
                "warning", "ActiveSpanTracker: {} open llm.call spans share parent_span_id={:016x} "
                "and the callback carries no LLM call id — skipping rather than "
                "guessing which one it belongs to",
                len(exact), parent_id,
            )
        return None

    def _on_ending(self, span: Span) -> None:
        pass

    def shutdown(self) -> None:
        # OTel may call this at process exit, after application log sinks close.
        spans = self._detach_spans(exclude_root_span=True, shutdown=True)
        self._drain_spans(spans, emit_diagnostics=False)

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        # Do NOT call flush_all_spans here — force_flush is called by
        # TracerProvider after a caller has closed its child spans. Closing
        # spans here would steal them from the operation that owns the trace.
        return True

    def flush_spans_for_trace(
        self,
        trace_id: int,
        exclude_root_span: bool = True,
        *,
        exclude_span_id: int | None = None,
    ) -> int:
        """Close orphan spans in one trace, retaining exclusions for their owners."""
        spans = self._detach_spans(
            trace_id=trace_id, exclude_root_span=exclude_root_span, exclude_span_id=exclude_span_id,
        )
        return self._drain_spans(spans, trace_id=trace_id, emit_diagnostics=True)

    def flush_all_spans(self, exclude_root_span: bool = True) -> int:
        """Close remaining spans, optionally retaining the current root."""
        spans = self._detach_spans(exclude_root_span=exclude_root_span)
        return self._drain_spans(spans, emit_diagnostics=True)

    def _detach_spans(
        self,
        *,
        exclude_root_span: bool,
        trace_id: int | None = None,
        exclude_span_id: int | None = None,
        shutdown: bool = False,
    ) -> list[Span]:
        """Claim spans atomically before end() calls back into the tracker."""
        root_span = _resolve_root_span() if exclude_root_span else None
        detached = []
        with self._lock:
            if self._shutdown:
                return []
            if shutdown:
                self._shutdown = True
                self._llm_spans_by_call_id.clear()
                self._llm_call_ids_by_span.clear()
            trace_ids = list(self._spans_by_trace) if trace_id is None else [trace_id]
            for tid in trace_ids:
                trace_spans = self._spans_by_trace.pop(tid, {})
                for span_id, span in trace_spans.items():
                    if span_id == exclude_span_id or _is_root_span(span, root_span):
                        if not shutdown:
                            self._spans_by_trace.setdefault(tid, {})[span_id] = span
                        continue
                    if not shutdown:
                        self._remove_llm_index((tid, span_id), span)
                    detached.append(span)
        return detached

    @staticmethod
    def _drain_spans(spans: list[Span], *, emit_diagnostics: bool, trace_id: int | None = None) -> int:
        """End in reverse start order so children can still mark their recording root."""
        reason = "trace_safety_flush" if trace_id is not None else "provider_shutdown_flush"
        closed = 0
        for span in reversed(spans):
            try:
                if not span.is_recording():
                    continue
                mark_span_forced_close(span, reason)
                span.end()
                closed += 1
                if emit_diagnostics:
                    _log_orphan_span(span)
            except Exception as exc:
                if emit_diagnostics:
                    _safe_log("warning", "ActiveSpanTracker: failed to close span: {}", exc)

        if emit_diagnostics and closed:
            if trace_id is None:
                _safe_log("info", "ActiveSpanTracker.flush_all_spans: closed {} spans", closed)
            else:
                _safe_log("info", "ActiveSpanTracker: closed {} spans for trace {:032x}", closed, trace_id)
        return closed


_active_span_tracker: ActiveSpanTracker | None = None


def get_active_span_tracker() -> ActiveSpanTracker | None:
    return _active_span_tracker


def set_active_span_tracker(tracker: ActiveSpanTracker | None) -> None:
    global _active_span_tracker
    _active_span_tracker = tracker


@dataclass
class LlmSpanState:
    """Per-call state attached to one open LLM span.

    State is stored on the span object itself (``span.otel_llm_state``),
    not in a ContextVar, so it survives asyncio context switches in
    streaming generators.

    Attributes:
        span: The open OTel span for this LLM call.
        start_ns: Monotonic-ns timestamp of when the span was opened.
        call_id: Id of the LLM request that opened this span, from the call
            scope in effect at the time. Empty when the call reached the
            callback framework without one; the span is then not indexed and
            its later callbacks resolve by parent matching instead.
        is_streaming: Whether this is a streaming (chunk-by-chunk) call.
        first_chunk_ns: Monotonic-ns of the first stream chunk; None until
            the first chunk arrives. The chunk may carry no model output
            (a role-only or heartbeat delta).
        last_chunk_ns: Monotonic-ns of the most recent stream chunk.
        response_started_ns: Monotonic-ns of when the provider's response
            headers arrived (time to first byte); None until reported.
        first_token_ns: Monotonic-ns of the first stream chunk that carries
            model output (content, reasoning, or a tool call fragment).
        last_token_ns: Monotonic-ns of the most recent chunk that carries
            model output.
        stream_event_sequence: Sequence number for additive stream events.
        reasoning_first_ns: Monotonic-ns of the first reasoning chunk.
        reasoning_last_ns: Monotonic-ns of the last reasoning chunk.
        reasoning_start_wall_ns: Wall-clock epoch (time.time_ns) captured
            at the first reasoning chunk.
        stream_phase: Kind and tool-call id of the stream phase in progress,
            None before the first chunk and after the stream is closed.
        stream_phase_last_sequence: Frame sequence of the most recent chunk
            in the current phase. A phase's closing marker can only be written
            once the phase is known to be over, so the frame that ended it has
            to be remembered until then.
        stream_opened: Whether the opening marker for this stream was written.
    """

    span: Span
    start_ns: int
    call_id: str = ""
    # External host request the model call serves, separate from ``call_id``.
    gateway_request_id: str = ""
    # openjiuwen.request.id propagated from the root/agent span at open time.
    propagated_request_id: str = ""
    enduser_id: str = ""
    is_streaming: bool = False
    first_chunk_ns: int | None = None
    last_chunk_ns: int | None = None
    response_started_ns: int | None = None
    first_token_ns: int | None = None
    last_token_ns: int | None = None
    stream_event_sequence: int = 0
    request_purpose: str = "assistant"
    message_occurrence_ids: tuple[str, ...] = ()
    message_metadata: tuple[Any, ...] = ()
    initial_trajectory_messages: tuple[dict[str, Any], ...] = ()
    context_window_committed: bool = False
    reasoning_first_ns: int | None = None
    reasoning_last_ns: int | None = None
    # Wall-clock epoch (time.time_ns) captured at the first reasoning chunk.
    # Span start/end must be wall-clock timestamps, but the measured duration
    # is a monotonic delta (reasoning_last_ns - reasoning_first_ns). end_time
    # is set to start + that delta so the UI span duration equals reasoning time.
    reasoning_start_wall_ns: int | None = None
    # Stream phase tracking. Individual frames travel on the stream-frame
    # channel; the span itself keeps only phase markers, so its event count
    # grows with the number of phases rather than with the answer's length.
    stream_phase: tuple[str, str] | None = None
    stream_phase_last_sequence: int = 0
    stream_opened: bool = False
    # Recorded input attributes as they held a model-group routed-model
    # placeholder, before the first route filled it. Each later route attempt
    # refills from these, so a failover renames the input to the route that
    # actually received it rather than keeping the first attempt's name.
    routed_input_original: dict[str, str] | None = None


_root_span_ctx: ContextVar[Span | None] = ContextVar("observability_root_span", default=None)
_root_session_ctx: ContextVar[str] = ContextVar("observability_root_session", default="")
_current_session_ctx: ContextVar[str] = ContextVar("observability_session_id", default="")

_root_registry: dict[str, Span] = {}
_root_registry_lock = threading.RLock()
_execution_subject_request_sequences: dict[tuple[str, str], int] = {}
_execution_subject_request_sequence_lock = threading.Lock()
_trajectory_subject_epochs: dict[tuple[str, str], str] = {}
_trajectory_subject_sequences: dict[tuple[str, str], int] = {}
_trajectory_subject_states: dict[
    tuple[str, str],
    tuple[str, tuple[tuple[str, str], ...]],
] = {}
_trajectory_subject_state_lock = threading.Lock()


@dataclass(frozen=True)
class TrajectoryExecution:
    """Identify one execution of a trajectory subject."""

    session_id: str
    subject_id: str
    token: str

    @property
    def key(self) -> tuple[str, str]:
        """Return the trajectory subject key."""
        return self.session_id, self.subject_id


@dataclass
class _TrajectoryExecutionState:
    execution: TrajectoryExecution
    producers: int = 0
    finished: bool = False
    preserve_window: bool = False


_trajectory_executions: dict[tuple[str, str], _TrajectoryExecutionState] = {}
_trajectory_execution: ContextVar[TrajectoryExecution | None] = ContextVar("trajectory_execution", default=None)
_suppressed_trajectory_keys: ContextVar[frozenset[tuple[str, str]]] = ContextVar(
    "suppressed_trajectory_keys",
    default=frozenset(),
)


def begin_trajectory_execution(session_id: str, subject_id: str) -> TrajectoryExecution:
    """Register an execution before it can produce trajectory events."""
    execution = TrajectoryExecution(_normalize_session_id(session_id), subject_id, uuid.uuid4().hex)
    with _trajectory_subject_state_lock:
        _trajectory_executions[execution.key] = _TrajectoryExecutionState(execution)
    return execution


def claim_trajectory_execution(session_id: str, subject_id: str) -> TrajectoryExecution | None:
    """Claim an unowned subject and report conflicts without replacing its owner."""
    execution = TrajectoryExecution(_normalize_session_id(session_id), subject_id, uuid.uuid4().hex)
    with _trajectory_subject_state_lock:
        if execution.key not in _trajectory_executions:
            _trajectory_executions[execution.key] = _TrajectoryExecutionState(execution)
            return execution
    logger.warning(
        "Trajectory window claim rejected for session %s, subject %s: execution already owns the window",
        execution.session_id,
        execution.subject_id,
    )
    return None


def is_trajectory_execution_active(execution: TrajectoryExecution) -> bool:
    """Return whether the execution still owns the subject and can accept producers."""
    with _trajectory_subject_state_lock:
        state = _trajectory_executions.get(execution.key)
        return state is not None and state.execution == execution and not state.finished


def current_trajectory_execution() -> TrajectoryExecution | None:
    """Return the execution bound to this producer."""
    return _trajectory_execution.get()


def is_trajectory_subject_suppressed(key: tuple[str, str]) -> bool:
    """Return whether the active scope suppresses writes for this subject."""
    return key in _suppressed_trajectory_keys.get()


def _release_trajectory_execution_locked(state: _TrajectoryExecutionState) -> None:
    key = state.execution.key
    if state.finished and not state.producers and _trajectory_executions.get(key) is state:
        _trajectory_executions.pop(key, None)
        if not state.preserve_window:
            _trajectory_subject_states.pop(key, None)
            _trajectory_subject_sequences.pop(key, None)
            _trajectory_subject_epochs.pop(key, None)


def finish_trajectory_execution(execution: TrajectoryExecution, *, preserve_window: bool = False) -> None:
    """Finish an execution, optionally keeping its window for a recorder rebuild."""
    with _trajectory_subject_state_lock:
        state = _trajectory_executions.get(execution.key)
        if state is not None and state.execution == execution:
            state.finished = True
            state.preserve_window |= preserve_window
            _release_trajectory_execution_locked(state)


def _retain_trajectory_producer(execution: TrajectoryExecution) -> _TrajectoryExecutionState | None:
    with _trajectory_subject_state_lock:
        state = _trajectory_executions.get(execution.key)
        if state is not None and state.execution == execution and not state.finished:
            state.producers += 1
            return state
    return None


def _leave_trajectory_producer(state: _TrajectoryExecutionState) -> None:
    with _trajectory_subject_state_lock:
        state.producers -= 1
        _release_trajectory_execution_locked(state)


def track_trajectory_task(task: asyncio.Task[Any]) -> TrajectoryExecution | None:
    """Retain the current execution until the background task exits and return its token."""
    execution = current_trajectory_execution()
    if execution is None:
        return None
    state = _retain_trajectory_producer(execution)
    if state is None:
        return None
    task.add_done_callback(lambda _: _leave_trajectory_producer(state))
    return execution


@contextmanager
def trajectory_producer(
    execution: TrajectoryExecution | None,
    *,
    inherit: bool = True,
    suppress_key: tuple[str, str] | None = None,
) -> Iterator[None]:
    """Bind a producer, optionally isolating a rejected or unbound scheduler round."""
    if execution is None and inherit and suppress_key is None:
        yield
        return
    state = _retain_trajectory_producer(execution) if execution is not None else None
    binding = _trajectory_execution.set(execution)
    suppression = None
    if suppress_key is not None:
        suppression = _suppressed_trajectory_keys.set(_suppressed_trajectory_keys.get() | {suppress_key})
    try:
        yield
    finally:
        # An abandoned async iterator can be finalized in a different context.
        with suppress(ValueError):
            if suppression is not None:
                _suppressed_trajectory_keys.reset(suppression)
            _trajectory_execution.reset(binding)
        if state is not None:
            _leave_trajectory_producer(state)


@contextmanager
def standalone_trajectory_execution(session_id: str) -> Iterator[None]:
    """Own a direct ReAct invocation when no outer runtime owns its window."""
    root = get_current_agent_span() or get_root_span(session_id=session_id)
    if root is None:
        yield
        return
    key = (
        str(root.attributes.get(GEN_AI_CONVERSATION_ID) or session_id),
        str(root.attributes.get(OJ_EXECUTION_SUBJECT_ID) or DEFAULT_EXECUTION_SUBJECT_ID),
    )
    if is_trajectory_subject_suppressed(key):
        yield
        return
    current = current_trajectory_execution()
    if current is not None and current.key == key and is_trajectory_execution_active(current):
        yield
        return
    execution = claim_trajectory_execution(*key)
    try:
        with trajectory_producer(execution, suppress_key=key if execution is None else None):
            yield
    finally:
        if execution is not None:
            finish_trajectory_execution(execution)


def _trajectory_write_allowed_locked(key: tuple[str, str]) -> bool:
    if is_trajectory_subject_suppressed(key):
        return False
    execution = current_trajectory_execution()
    state = _trajectory_executions.get(key)
    if execution is None or execution.key != key:
        return state is None
    return state is not None and state.execution == execution and (not state.finished or state.producers > 0)

# One subject's compaction operations, in the order they were first seen, so
# every attempt of one operation reports the same number.
_context_compaction_numbers: dict[tuple[str, str], dict[str, int]] = {}
_context_compaction_number_lock = threading.Lock()
_ambient_root_span: Span | None = None


def _normalize_session_id(session_id: str | None) -> str:
    return str(session_id or "")


def set_current_session_id(session_id: str | None = None) -> None:
    """Bind the current generic observability session for callback lookup."""
    _current_session_ctx.set(_normalize_session_id(session_id))


def get_current_session_id() -> str:
    return _current_session_ctx.get()


def clear_current_session_id() -> None:
    _current_session_ctx.set("")


def next_execution_subject_request_number(
    *,
    session_id: str,
    subject_id: str,
) -> int:
    """Allocate the next request number for one subject within one session."""
    key = (_normalize_session_id(session_id), str(subject_id))
    with _execution_subject_request_sequence_lock:
        request_number = _execution_subject_request_sequences.get(key, 0) + 1
        _execution_subject_request_sequences[key] = request_number
    return request_number


def context_compaction_number(
    *,
    session_id: str,
    subject_id: str,
    operation_id: str,
) -> int:
    """Return which compaction this operation is for one subject.

    The number belongs to the operation, not to the model call that carries
    it: a throttled compaction is retried, and every attempt must state the
    same number so a reader sees one compaction that took several tries
    rather than several compactions.

    Args:
        session_id: Session the compaction belongs to.
        subject_id: Execution subject whose context is being compacted.
        operation_id: Identity of the compaction operation.

    Returns:
        The operation's number within the subject, counting from one. Zero
        when the caller cannot name the session, subject or operation.
    """
    normalized_operation = str(operation_id or "").strip()
    normalized_subject = str(subject_id or "").strip()
    session = _normalize_session_id(session_id)
    if not normalized_operation or not normalized_subject or not session:
        return 0
    key = (session, normalized_subject)
    with _context_compaction_number_lock:
        assigned = _context_compaction_numbers.setdefault(key, {})
        existing = assigned.get(normalized_operation)
        if existing is not None:
            return existing
        number = len(assigned) + 1
        assigned[normalized_operation] = number
    return number


def current_context_window_messages(
    *,
    session_id: str,
    subject_id: str,
) -> list[dict[str, Any]] | None:
    """Return the messages of one subject's last committed context window.

    The canonical state keeps each message as its serialized fingerprint,
    which is the message itself in JSON form, so the window is rebuilt from
    it without a second copy of every message.

    Returns:
        The messages in window order, or None when the subject has not
        committed a window yet.
    """
    key = (_normalize_session_id(session_id), str(subject_id))
    with _trajectory_subject_state_lock:
        state = _trajectory_subject_states.get(key)
        if state is None:
            return None
        return [json.loads(fingerprint) for _message_id, fingerprint in state[1]]


def advance_context_window(
    *,
    session_id: str,
    subject_id: str,
    window_id: str,
    messages: list[dict[str, Any]],
) -> tuple[str, int, str | None, list[dict[str, Any]], bool] | None:
    """Atomically advance one subject's canonical context-window state.

    Occurrence identity is the message_id carried by each canonical message.
    Content equality is deliberately never used to join occurrences.
    """
    key = (_normalize_session_id(session_id), str(subject_id))
    current: tuple[tuple[str, str], ...] = tuple(
        (
            str(message.get("message_id", "")),
            json.dumps(message, ensure_ascii=False, sort_keys=True, default=str),
        )
        for message in messages
    )
    with _trajectory_subject_state_lock:
        if not _trajectory_write_allowed_locked(key):
            return None
        previous = _trajectory_subject_states.get(key)
        is_epoch_baseline = previous is None
        sequence_epoch, sequence = _next_trajectory_subject_position_locked(key)
        base_window_id = previous[0] if previous is not None else None
        before = previous[1] if previous is not None else ()

        before_by_id = {
            message_id: (index, fingerprint)
            for index, (message_id, fingerprint) in enumerate(before)
        }
        current_by_id = {
            message_id: (index, fingerprint, messages[index])
            for index, (message_id, fingerprint) in enumerate(current)
        }
        delta: list[dict[str, Any]] = []

        if not is_epoch_baseline:
            for message_id, (index, _fingerprint) in before_by_id.items():
                if message_id not in current_by_id:
                    delta.append({"op": "remove", "message_id": message_id, "index": index})

            for message_id, (index, fingerprint, message) in current_by_id.items():
                prior = before_by_id.get(message_id)
                if prior is None:
                    delta.append({
                        "op": "insert",
                        "message_id": message_id,
                        "index": index,
                        "message": deepcopy(message),
                    })
                    continue
                prior_index, prior_fingerprint = prior
                if prior_index != index:
                    delta.append({
                        "op": "move",
                        "message_id": message_id,
                        "from_index": prior_index,
                        "index": index,
                    })
                if prior_fingerprint != fingerprint:
                    delta.append({
                        "op": "replace",
                        "message_id": message_id,
                        "index": index,
                        "message": deepcopy(message),
                    })

        _trajectory_subject_states[key] = (str(window_id), current)
        return sequence_epoch, sequence, base_window_id, delta, is_epoch_baseline


def next_trajectory_subject_position(*, session_id: str, subject_id: str) -> tuple[str, int] | None:
    """Allocate one epoch-scoped sequence shared by every v2 event kind."""
    key = (_normalize_session_id(session_id), str(subject_id))
    with _trajectory_subject_state_lock:
        if not _trajectory_write_allowed_locked(key):
            return None
        return _next_trajectory_subject_position_locked(key)


def _next_trajectory_subject_position_locked(key: tuple[str, str]) -> tuple[str, int]:
    epoch = _trajectory_subject_epochs.get(key)
    if epoch is None:
        epoch = uuid.uuid4().hex
        _trajectory_subject_epochs[key] = epoch
    sequence = _trajectory_subject_sequences.get(key, 0) + 1
    _trajectory_subject_sequences[key] = sequence
    return epoch, sequence


def set_root_span(span: Span, *, session_id: str | None = None) -> None:
    """Bind a live root span and optionally register it for one session."""
    sid = _normalize_session_id(session_id)
    _root_span_ctx.set(span)
    _root_session_ctx.set(sid)
    if sid:
        with _root_registry_lock:
            _root_registry[sid] = span


@contextmanager
def bind_root_span_context(span: Span | None, *, session_id: str) -> Iterator[None]:
    """Temporarily bind a root span to a session in this execution context only.

    Unlike :func:`set_root_span`, this does not add an entry to the shared
    session registry. It is for child executions whose callback session differs
    from the session that owns the root span.
    """
    sid = _normalize_session_id(session_id)
    if span is None or not sid:
        yield
        return

    span_token = _root_span_ctx.set(span)
    session_token = _root_session_ctx.set(sid)
    try:
        yield
    finally:
        _root_session_ctx.reset(session_token)
        _root_span_ctx.reset(span_token)


def get_root_span(*, session_id: str | None = None) -> Span | None:
    """Resolve a live root, preferring recording context then session registry.

    The session registry is only ever consulted by session id. A caller with no
    session in reach never adopts a root registered for some session: sessions
    of different modes (single agent, Team) run side by side in one process,
    and "the only live root" is merely whichever session happens to be running,
    not the caller's. Hosts that cannot flow context opt in explicitly through
    :func:`set_ambient_root_span`.
    """
    requested_sid = _normalize_session_id(session_id)
    if not requested_sid:
        requested_sid = get_current_session_id()
    contextual = _root_span_ctx.get()
    contextual_sid = _root_session_ctx.get()
    if contextual is not None and contextual.is_recording():
        session_matches = not requested_sid or not contextual_sid or contextual_sid == requested_sid
        if session_matches:
            return contextual

    if requested_sid:
        return _registered_root_span(requested_sid)
    if _ambient_root_span is not None and _ambient_root_span.is_recording():
        return _ambient_root_span
    return None


def get_session_root_span(session_id: str) -> Span | None:
    """Return the live root owned by exactly *session_id*, or None.

    Unlike :func:`get_root_span`, nothing but that session's own root ever
    answers: neither the ambient root nor any other session's registered root
    is a fallback. A root bound to the current execution context counts unless
    it was bound for a different session — a binding without a session is this
    execution's own root, since a ContextVar never carries another task's
    binding. Use it wherever the caller knows its session and adopting a
    foreign root would merge two sessions' traces.

    Args:
        session_id: Session whose root is looked up; must be non-empty.

    Returns:
        The session's recording root span, or None when it has none.

    Raises:
        ValueError: If *session_id* is empty.
    """
    sid = _normalize_session_id(session_id)
    if not sid:
        raise ValueError("session_id is required")
    contextual = _root_span_ctx.get()
    contextual_sid = _root_session_ctx.get()
    if contextual is not None and contextual.is_recording() and contextual_sid in ("", sid):
        return contextual
    return _registered_root_span(sid)


def _registered_root_span(session_id: str) -> Span | None:
    """Return the live root registered for *session_id*, dropping a stale entry."""
    with _root_registry_lock:
        registered = _root_registry.get(session_id)
        if registered is not None and registered.is_recording():
            return registered
        if registered is not None:
            _root_registry.pop(session_id, None)
        return None


def get_bound_root_span() -> Span | None:
    """Return only the root span bound to the current execution context.

    Unlike :func:`get_root_span`, this deliberately does not consult the
    session registry or process-wide fallback. Host-specific root facades use
    it when a missing context binding must not resolve another operation.
    """
    span = _root_span_ctx.get()
    if span is not None and span.is_recording():
        return span
    return None


def clear_root_span(
    *,
    session_id: str | None = None,
    expected_span: Span | None = None,
) -> None:
    """Clear a root binding without deleting a concurrent replacement."""
    sid = _normalize_session_id(session_id)
    contextual = _root_span_ctx.get()
    contextual_sid = _root_session_ctx.get()
    if expected_span is not None:
        if contextual is expected_span:
            _root_span_ctx.set(None)
            _root_session_ctx.set("")
    elif not sid or contextual_sid == sid:
        _root_span_ctx.set(None)
        _root_session_ctx.set("")

    with _root_registry_lock:
        if sid:
            current = _root_registry.get(sid)
            if expected_span is None or current is expected_span:
                _root_registry.pop(sid, None)
        elif expected_span is not None:
            for key, current in list(_root_registry.items()):
                if current is expected_span:
                    _root_registry.pop(key, None)
        elif contextual is not None:
            for key, current in list(_root_registry.items()):
                if current is contextual:
                    _root_registry.pop(key, None)


def set_ambient_root_span(span: Span | None) -> None:
    """Register a process-wide fallback root for hosts without context flow."""
    global _ambient_root_span
    _ambient_root_span = span


def clear_ambient_root_span() -> None:
    """Drop the process-wide fallback root."""
    global _ambient_root_span
    _ambient_root_span = None


def _resolve_root_span() -> Span | None:
    """Resolve the current root for tracker lookup."""
    return get_root_span()


_current_agent_span: ContextVar[Span | None] = ContextVar("_current_agent_span", default=None)


def get_current_agent_span() -> Span | None:
    return _current_agent_span.get()


def set_current_agent_span(span: Span | None) -> None:
    _current_agent_span.set(span)


def _log_orphan_span(span: Span) -> None:
    """Report a completed safety close without manufacturing normal LLM output."""
    state = getattr(span, "otel_llm_state", None)
    if state is None:
        _safe_log(
            "warning", "ORPHAN non-LLM span at flush: name={} span_id={:016x} — span was never properly closed",
            getattr(span, "name", "<no-name>"), span.context.span_id,
        )
    else:
        _safe_log(
            "warning", "ORPHAN LLM span at flush: span_id={:016x} streaming={} first_chunk_ns={} "
            "— span was opened but never properly closed; its normal close callback did not fire",
            span.context.span_id, getattr(state, "is_streaming", None), getattr(state, "first_chunk_ns", None),
        )


def cascade_close_children() -> int:
    """End all open child llm/tool spans on the current context.

    The single source of truth for cascade-close — called from
    ``AgentSpanScope.close`` (rail) and ``close_current_agent_span`` below.
    Spans reaching this path had their normal close callback fail to fire.
    They retain UNSET status, receive an explicit forced-close marker, and
    immediately mark the recording trace root so a later flush cannot erase
    the fact by removing them from the tracker first.

    Returns:
        Number of child spans ended by this safety net.
    """
    closed_count = 0
    agent_span = _current_agent_span.get()
    agent_span_id = (
        agent_span.context.span_id
        if agent_span is not None and agent_span.context is not None
        else None
    )
    remaining_tool_spans: dict[str, list[Span]] = {}
    for tool_name, bucket in _tool_span_map.get().items():
        remaining_bucket: list[Span] = []
        for ts in bucket:
            parent_span_id = getattr(getattr(ts, "parent", None), "span_id", None)
            belongs_to_current_agent = (
                agent_span_id is None or parent_span_id == agent_span_id
            )
            if ts.is_recording() and belongs_to_current_agent:
                logger.warning(
                    "ORPHAN tool span in cascade-close: name={} span_id={:016x} — "
                    "on_tool_call_finished/on_tool_call_error did not fire",
                    ts.name if hasattr(ts, 'name') else '<no-name>',
                    ts.context.span_id if hasattr(ts, 'context') and ts.context else 0,
                )
                mark_span_forced_close(ts, "missing_tool_terminal_callback")
                ts.end()
                closed_count += 1
            elif ts.is_recording():
                remaining_bucket.append(ts)
        if remaining_bucket:
            remaining_tool_spans[tool_name] = remaining_bucket
    _tool_span_map.set(remaining_tool_spans)

    # Close llm.call spans belonging to the current agent span.
    tracker = get_active_span_tracker()
    if tracker is not None and agent_span is not None:
        closed_count += tracker.close_llm_spans_by_parent(agent_span.context.span_id)
    return closed_count


def close_current_agent_span() -> None:
    from opentelemetry.trace import Status, StatusCode

    # Drain child LLM / tool spans before closing the parent agent span.
    cascade_close_children()

    current = _current_agent_span.get()
    if current is not None and current.is_recording():
        logger.warning(
            "otel: close_current_agent_span - closing name={}, span_id={:016x}",
            current.name if hasattr(current, 'name') else 'unknown',
            current.context.span_id if hasattr(current, 'context') else 0,
        )
        current.set_status(Status(StatusCode.OK))
        current.end()
        _current_agent_span.set(None)


def get_current_llm_span() -> Span | None:
    tracker = get_active_span_tracker()
    if tracker is None:
        return None
    return tracker.peek_current_llm_span()


def pop_current_llm_span() -> Span | None:
    tracker = get_active_span_tracker()
    if tracker is None:
        return None
    return tracker.pop_current_llm_span()


# Tool spans are keyed by tool_name because the framework triggers
# TOOL_CALL_STARTED and TOOL_CALL_FINISHED with tool_name as the only
# correlation key. Concurrent tools with the same name in the same task
# are assumed not to occur (tool calls are sequential within an agent
# loop iteration); if that ever changes, switch to tool_id.
_tool_span_map: ContextVar[dict[str, list[Span]]] = ContextVar("_otel_tool_span_map", default={})


# A tool executed on behalf of an agent that records its own trajectory (an
# external harness member reaching a local tool through this process) must not
# also be recorded here: the span would land in the lane of whichever agent
# happens to own this context, which is not the caller.
_suppressed_tool_names: ContextVar[frozenset[str]] = ContextVar(
    "_otel_suppressed_tool_names",
    default=frozenset(),
)


@contextmanager
def suppressed_tool_spans(tool_name: str) -> Iterator[None]:
    """Run ``tool_name`` without recording a tool span for it in this context.

    For a tool call the caller records itself, in a lane of its own. Only the
    caller knows that; nothing about the execution says so. The suppression
    names the one tool it covers, so work the call goes on to dispatch keeps
    being recorded.

    Args:
        tool_name: The tool whose span this context does not record.
    """
    token = _suppressed_tool_names.set(_suppressed_tool_names.get() | {tool_name})
    try:
        yield
    finally:
        _suppressed_tool_names.reset(token)


def tool_spans_suppressed(tool_name: str) -> bool:
    """Return whether this context records a span for ``tool_name``."""
    return tool_name in _suppressed_tool_names.get()


def push_tool_span(tool_name: str, span: Span) -> None:
    """Push a tool span keyed by tool_name."""
    mapping = dict(_tool_span_map.get())
    bucket = list(mapping.get(tool_name, []))
    bucket.append(span)
    mapping[tool_name] = bucket
    _tool_span_map.set(mapping)


def clear_tool_span_context() -> None:
    """Discard tool-span bindings inherited from another execution context."""
    _tool_span_map.set({})


def get_current_tool_span() -> Span | None:
    """Return the innermost tool span still executing in this context.

    The tool call a sub-agent is dispatched from: the sub-agent runs *inside*
    ``tool.task`` (or a platform's own agent tool), so its agent span belongs
    under that tool span rather than beside it.

    Tool spans are keyed by name with no cross-key ordering, so the innermost
    one is the latest-started still-recording span — tool calls are sequential
    within an agent loop, which makes start time an unambiguous order.

    Returns:
        The innermost open tool span, or None when no tool call is running.
    """
    open_spans: list[Span] = []
    for bucket in _tool_span_map.get().values():
        open_spans.extend(span for span in bucket if span.is_recording())
    if not open_spans:
        return None
    return max(open_spans, key=lambda span: getattr(span, "start_time", 0) or 0)


def pop_tool_span(tool_name: str) -> Span | None:
    """Pop the most recent open tool span for tool_name, or None."""
    mapping = dict(_tool_span_map.get())
    bucket = list(mapping.get(tool_name, []))
    if not bucket:
        return None
    span = bucket.pop()
    if bucket:
        mapping[tool_name] = bucket
    else:
        mapping.pop(tool_name, None)
    _tool_span_map.set(mapping)
    return span


def pop_any_tool_span() -> Span | None:
    mapping = dict(_tool_span_map.get())
    if not mapping:
        return None
    tool_name = next(iter(mapping))
    bucket = list(mapping[tool_name])
    if not bucket:
        mapping.pop(tool_name, None)
        _tool_span_map.set(mapping)
        return None
    span = bucket.pop()
    if bucket:
        mapping[tool_name] = bucket
    else:
        mapping.pop(tool_name, None)
    _tool_span_map.set(mapping)
    return span


def reset_state() -> None:
    """Reset all per-task span trackers. Used by tests between cases."""
    clear_root_span()
    _current_agent_span.set(None)
    _tool_span_map.set({})
    clear_current_session_id()
    clear_ambient_root_span()
    with _root_registry_lock:
        _root_registry.clear()
    with _execution_subject_request_sequence_lock:
        _execution_subject_request_sequences.clear()
    with _trajectory_subject_state_lock:
        _trajectory_subject_epochs.clear()
        _trajectory_subject_sequences.clear()
        _trajectory_subject_states.clear()
        _trajectory_executions.clear()
    with _context_compaction_number_lock:
        _context_compaction_numbers.clear()


def flush_child_spans(*, trace_id: int | None = None) -> int:
    """Flush pending child spans for a specific trace.

    When *trace_id* is provided explicitly, only that trace's spans are
    closed; unrelated traces are never touched.

    When *trace_id* is ``None``, the call site must be operating while the
    trace's root span is still resolvable — its ContextVar binding, or the
    ambient registration (e.g. ``cascade_close_children`` during an
    agent-span close).  In that case the trace_id is discovered from it.

    The previous ``flush_all_spans`` fallback (when the root ContextVar
    was ``None``) has been **removed** — it could steal spans belonging to
    other still-running traces.
    """
    tracker = get_active_span_tracker()
    if tracker is None:
        return 0

    try:
        effective_trace_id: int | None = trace_id
        if effective_trace_id is None:
            root_span = _resolve_root_span()
            if root_span is not None and hasattr(root_span, 'context') and root_span.context:
                effective_trace_id = root_span.context.trace_id

        if effective_trace_id is not None:
            root_span = _resolve_root_span()
            root_span_id = None
            if root_span is not None and hasattr(root_span, "context") and root_span.context:
                root_span_id = root_span.context.span_id
            closed = tracker.flush_spans_for_trace(
                effective_trace_id,
                exclude_root_span=True,
                exclude_span_id=root_span_id,
            )
            if closed > 0:
                _safe_log(
                    "info", "flush_child_spans: closed {} spans for trace {:032x}",
                    closed, effective_trace_id,
                )
            return closed
        else:
            _safe_log(
                "warning", "flush_child_spans: cannot determine trace_id — no root span in "
                "ContextVar and no explicit trace_id provided; skipping flush"
            )
            return 0
    except Exception as exc:
        _safe_log("warning", "flush_child_spans: ActiveSpanTracker failed: {}", exc)
        return 0
