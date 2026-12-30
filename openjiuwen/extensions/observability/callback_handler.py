# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""OpenTelemetry handlers for AsyncCallbackFramework events.

Agent spans are created per iteration by the host integration. This handler
manages the generic LLM/tool span lifecycle and root metadata propagation.
"""

from __future__ import annotations

import json
import threading
from collections import OrderedDict
import time
import uuid
from collections.abc import Mapping
from dataclasses import asdict, is_dataclass
from enum import Enum
from typing import Any

from opentelemetry import trace
from opentelemetry import context as otel_context
from opentelemetry.trace import (
    Span,
    SpanKind,
    Status,
    StatusCode,
    Tracer,
    set_span_in_context,
)

from openjiuwen.extensions.observability.output_text import extract_output_text
from openjiuwen.extensions.observability.redaction import (
    redact_completion,
    redact_error_summary,
    redact_prompt,
    redact_system_prompt,
)
from openjiuwen.extensions.observability.config import ObservabilityConfig
from openjiuwen.extensions.observability.demand import (
    publish_span_snapshot,
    publish_stream_frame,
)
from openjiuwen.extensions.observability.span_record_processor import StreamFrameRecord
from openjiuwen.extensions.observability.error_reporting import record_span_error
from openjiuwen.extensions.observability.trajectory_events import (
    REQUEST_SYSTEM_SLOT_PREFIX,
    emit_context_window_commit,
)
from openjiuwen.extensions.observability.semconv import (
    AT_MEMBER_NAME,

    ERROR_TYPE,
    GEN_AI_AGENT_DESCRIPTION,
    GEN_AI_AGENT_ID,
    GEN_AI_AGENT_NAME,
    GEN_AI_AGENT_VERSION,
    GEN_AI_CONVERSATION_ID,
    GEN_AI_INPUT_MESSAGES,
    GEN_AI_OPERATION_NAME,
    GEN_AI_OUTPUT_MESSAGES,
    GEN_AI_PROVIDER_NAME,
    GEN_AI_REQUEST_MAX_TOKENS,
    GEN_AI_REQUEST_MODEL,
    GEN_AI_REQUEST_STREAM,
    GEN_AI_REQUEST_TEMPERATURE,
    GEN_AI_REQUEST_TOP_P,
    GEN_AI_RESPONSE_FINISH_REASONS,
    GEN_AI_RESPONSE_ID,
    GEN_AI_RESPONSE_MODEL,
    GEN_AI_RESPONSE_TIME_TO_FIRST_CHUNK,
    GEN_AI_SYSTEM_INSTRUCTIONS,
    GEN_AI_TOOL_CALL_ARGUMENTS,
    GEN_AI_TOOL_CALL_ID,
    GEN_AI_TOOL_CALL_RESULT,
    GEN_AI_TOOL_NAME,
    GEN_AI_TOOL_DEFINITIONS,
    GEN_AI_USAGE_CACHE_WRITE_INPUT_TOKENS,
    GEN_AI_USAGE_CACHE_READ_INPUT_TOKENS,
    GEN_AI_USAGE_INPUT_TOKENS,
    GEN_AI_USAGE_OUTPUT_TOKENS,
    GEN_AI_USAGE_REASONING_OUTPUT_TOKENS,
    OJ_AGENT_MODE,
    OJ_EVENT_SEQUENCE,
    OJ_EXECUTION_SUBJECT_DISPLAY_NAME,
    OJ_EXECUTION_SUBJECT_ID,
    OJ_EXECUTION_SUBJECT_KIND,
    OJ_EXECUTION_SUBJECT_PARENT_ID,
    OJ_EXECUTION_SUBJECT_REQUEST_NUMBER,
    OJ_EXECUTION_SUBJECT_SESSION_ID,
    OJ_GEN_AI_RESPONSE_COMPLETION_TOKEN_IDS,
    OJ_GEN_AI_INPUT_MESSAGE_PROVENANCE,
    OJ_GEN_AI_REASONING_DURATION_MS,
    OJ_GEN_AI_REASONING_TIMING,
    OJ_GEN_AI_REASONING_TIMING_UNMEASURED,
    OJ_GEN_AI_RESPONSE_LOGPROBS,
    OJ_GEN_AI_RESPONSE_PARSER_RESULT,
    OJ_GEN_AI_RESPONSE_PROVIDER_CONTENT,
    OJ_GEN_AI_RESPONSE_PROMPT_TOKEN_IDS,
    OJ_GEN_AI_RESPONSE_PROVIDER_METADATA,
    OJ_GEN_AI_RESPONSE_TIME_TO_FIRST_BYTE_MS,
    OJ_GEN_AI_RESPONSE_TIME_TO_FIRST_TOKEN_MS,
    OJ_GEN_AI_RESPONSE_TOTAL_LATENCY_MS,
    OJ_GEN_AI_RESPONSE_TPOT_MS,
    OJ_GEN_AI_USAGE_INPUT_COST,
    OJ_GEN_AI_USAGE_OUTPUT_COST,
    OJ_GEN_AI_USAGE_TOTAL_COST,
    OJ_INFERENCE_ID,
    OJ_MODEL_GROUP_ID,
    OJ_MODEL_GROUP_ROUTE_ID,
    OJ_MODEL_REQUEST_BODY,
    OJ_MODEL_REQUEST_DISPATCH_SEQUENCE,
    OJ_MODEL_REQUEST_FAILURE_REASON,
    OJ_MODEL_REQUEST_INPUT_REF,
    OJ_MODEL_REQUEST_MANAGEMENT,
    OJ_MODEL_REQUEST_OPERATION_STATUS,
    ENDUSER_ID,
    OJ_GATEWAY_REQUEST_ID,
    OJ_LLM_REQUEST_ID,
    OJ_REQUEST_ID,
    OJ_REQUEST_MESSAGE_COUNT,
    OJ_REQUEST_NUMBER,
    OJ_REQUEST_PURPOSE,
    OJ_GOAL_ID, OJ_GOAL_ATTEMPT_NUMBER, OJ_GOAL_ASSESSMENT_ID, OJ_GOAL_STRATEGY,
    OJ_REQUEST_RETRY_COUNT,
    OJ_RUN_ID,
    OJ_SPAN_INPUT,
    OJ_SPAN_OUTPUT,
    OJ_STEP_ID,
    OJ_STEP_NUMBER,
    OJ_STREAM_CLOSE_EVENT,
    OJ_STREAM_FRAME_COUNT,
    OJ_STREAM_FRAME_EVENT,
    OJ_STREAM_KIND,
    OJ_STREAM_OPEN_EVENT,
    OJ_STREAM_PHASE_CLOSE_EVENT,
    OJ_STREAM_PHASE_FIRST_SEQUENCE,
    OJ_STREAM_PHASE_LAST_SEQUENCE,
    OJ_STREAM_PHASE_OPEN_EVENT,
    OJ_TRAJECTORY_SCHEMA_VERSION,
    TRAJECTORY_SPAN_SCHEMA_VERSION,
    OJ_TRAJECTORY_RECORD_KIND,
    OJ_TOOL_AUTHORITATIVE,
    OJ_TOOL_PROTOCOL,
    OJ_TOOL_RESOURCE_ID,
    OJ_TRACE_ROOT,
    OJ_TURN_ID,
    OJ_TURN_NUMBER,
)
from openjiuwen.extensions.observability.tool_outcome import (
    TOOL_REPORTED_FAILURE,
    tool_failure_reason,
    tool_result_for_exception,
)
from openjiuwen.extensions.observability.span_context import (
    LlmSpanState,
    get_active_span_tracker,
    get_current_agent_span,
    get_current_llm_span,
    get_current_session_id,
    get_current_tool_span,
    get_root_span,
    next_execution_subject_request_number,
    pop_current_llm_span,
    pop_tool_span,
    push_tool_span,
    set_current_session_id,
    tool_spans_suppressed,
)
from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.llm.schema.message import (
    OPENJIUWEN_MESSAGE_ORIGIN_EXTERNAL_USER,
    OPENJIUWEN_MESSAGE_ORIGIN_HARNESS_INTERNAL,
    OPENJIUWEN_MESSAGE_ORIGIN_METADATA,
    OPENJIUWEN_MESSAGE_PROVENANCE_METADATA,
    OPENJIUWEN_MESSAGE_SOURCE_KIND_METADATA,
)
from openjiuwen.core.foundation.llm.schema.message_chunk import AssistantMessageChunk
from openjiuwen.core.foundation.llm.utils.responses_items import reply_items_summary
from openjiuwen.core.foundation.llm.model_clients.intelli_router_model_client import (
    fill_routed_model,
    has_routed_model_placeholder,
)
from openjiuwen.core.foundation.llm.call_scope import (
    current_llm_observation_context,
    expects_unified_llm_completion,
    get_current_llm_call_id,
    is_llm_observation_suppressed,
)
from openjiuwen.extensions.observability.content_addressing import (
    build_sequence,
    sequence_reference,
)
from openjiuwen.extensions.observability.sequence_registry import (
    materialize_stated_value,
    register_sequence,
)


_TRACER_NAME = "openjiuwen.extensions.observability"
_REQUEST_SEQUENCE_LOCK = threading.Lock()
_MODEL_REQUEST_SEQUENCE_LOCK = threading.Lock()
# Counter attached to the root span so it dies with the run. Namespaced because
# the span object belongs to the OpenTelemetry SDK, not to this handler.
_REQUEST_SEQUENCE_ATTR = "_otel_llm_request_sequence"
_MODEL_REQUEST_SEQUENCE_ATTR = "_otel_model_request_dispatch_sequence"
# Fallback LLM request counters for calls made while no root span is
# resolvable, keyed by session. Bounded because nothing signals when a session
# is done; the counter for a live session is always among the most recent.
# Guarded by _REQUEST_SEQUENCE_LOCK.
_MAX_FALLBACK_REQUEST_SEQUENCES = 256
_FALLBACK_REQUEST_SEQUENCES: OrderedDict[str, int] = OrderedDict()
_FALLBACK_MODEL_REQUEST_SEQUENCES: OrderedDict[str, int] = OrderedDict()
_PROVIDER_METADATA_ALLOWLIST = frozenset({
    "system_fingerprint",
    "service_tier",
    "status",
    "stop_reason",
    "stop_sequence",
    "incomplete_details",
})
# Keyword arguments the runner injects into every tool invocation. They are
# call context, not model output, so they never belong in
# ``gen_ai.tool.call.arguments``.
_INJECTED_TOOL_KWARGS = frozenset({"session", "_tool_callback_context"})


def _coerce_message_content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    try:
        return json.dumps(content, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(content)


def _message_role(msg: Any) -> str:
    if isinstance(msg, dict):
        return str(msg.get("role", ""))
    return str(getattr(msg, "role", ""))


def _message_content(msg: Any) -> Any:
    if isinstance(msg, dict):
        return msg.get("content", "")
    return getattr(msg, "content", "")


def _serialize_tool_calls(tool_calls: Any) -> str:
    """Serialize tool_calls to JSON string for OTel span attribute."""
    if not tool_calls:
        return ""
    items = []
    for tc in tool_calls:
        if hasattr(tc, "model_dump"):
            items.append(tc.model_dump(exclude_none=True))
        elif isinstance(tc, dict):
            items.append(tc)
        else:
            items.append(str(tc))
    try:
        return json.dumps(items, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(items)


def _set_sequence_addressed_attribute(span: Any, key: str, value: str) -> None:
    """State one restated attribute, as a sequence reference when it registers.

    The GenAI convention has every model call restate the whole conversation,
    and a span stays in memory until export -- stating the value inline puts
    hundreds of kilobytes on every queued chat span. Stating the reference
    instead leaves the full value in the registry, where the storage encode
    resolves it back into the record and the readable encode states it
    verbatim, so every downstream consumer keeps receiving what it received
    before.

    Falls back to stating the full value when the value does not address
    (not an array) or when the registry is over its byte cap: the fallback is
    the pre-registry behavior, never a dropped attribute.
    """
    sequence = build_sequence(key, value)
    if sequence is None or not register_sequence(sequence):
        span.set_attribute(key, value)
        return
    span.set_attribute(key, sequence_reference(sequence.seq_hash, sequence.depth))


def _get_field(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


def _attribute_text(attributes: Any, key: str) -> str | None:
    """Return one span attribute as trimmed text, or None when it is absent."""
    value = attributes.get(key)
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _trajectory_message_origin(
    message: Any,
    source_metadata: Any = None,
) -> dict[str, str]:
    """Return explicit origin facts without inspecting message content."""
    metadata = _get_field(message, "metadata")
    if not isinstance(metadata, Mapping):
        metadata = {}
    fallback_metadata = source_metadata if isinstance(source_metadata, Mapping) else {}
    origin = (
        metadata.get(OPENJIUWEN_MESSAGE_ORIGIN_METADATA)
        or fallback_metadata.get(OPENJIUWEN_MESSAGE_ORIGIN_METADATA)
    )
    external_user = (
        _message_role(message) == "user"
        and origin == OPENJIUWEN_MESSAGE_ORIGIN_EXTERNAL_USER
    )
    result = {
        "origin": (
            OPENJIUWEN_MESSAGE_ORIGIN_EXTERNAL_USER
            if external_user
            else OPENJIUWEN_MESSAGE_ORIGIN_HARNESS_INTERNAL
        )
    }
    source_kind = (
        metadata.get(OPENJIUWEN_MESSAGE_SOURCE_KIND_METADATA)
        or fallback_metadata.get(OPENJIUWEN_MESSAGE_SOURCE_KIND_METADATA)
    )
    if external_user and isinstance(source_kind, str) and source_kind.strip():
        result["source_kind"] = source_kind.strip()
    return result


def _json_value_if_unchanged(raw: str, redacted: str) -> Any:
    """Retain JSON structure when redaction/truncation did not alter it."""
    if redacted != raw:
        return redacted
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return redacted


def _controlled_string(value: Any) -> str:
    """Return a bounded string fallback that cannot raise user code errors."""
    try:
        if type(value).__str__ is object.__str__:
            return f"<{type(value).__name__}>"
        rendered = str(value)
    except Exception:
        return f"<{type(value).__name__}>"
    return rendered[:1024]


def _json_compatible(
    value: Any,
    *,
    depth: int = 0,
    seen: set[int] | None = None,
) -> Any:
    """Normalize one model/tool schema value without leaking user exceptions."""
    if depth > 20:
        return f"<max-depth:{type(value).__name__}>"
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    active_ids = seen if seen is not None else set()
    value_id = id(value)
    if value_id in active_ids:
        return f"<recursive:{type(value).__name__}>"
    active_ids.add(value_id)
    try:
        if isinstance(value, Enum):
            return _json_compatible(value.value, depth=depth + 1, seen=active_ids)
        model_dump = getattr(value, "model_dump", None)
        if callable(model_dump):
            for kwargs in (
                {"mode": "json", "exclude_none": True},
                {"exclude_none": True},
                {},
            ):
                try:
                    dumped = model_dump(**kwargs)
                except Exception as exc:
                    # Signature probing: older pydantic rejects newer kwargs.
                    logger.debug("otel: model_dump({}) rejected - {}", kwargs, exc)
                    continue
                return _json_compatible(dumped, depth=depth + 1, seen=active_ids)
            return _controlled_string(value)
        if is_dataclass(value) and not isinstance(value, type):
            try:
                dumped = asdict(value)
            except Exception:
                return _controlled_string(value)
            return _json_compatible(dumped, depth=depth + 1, seen=active_ids)
        if isinstance(value, Mapping):
            normalized: dict[str, Any] = {}
            try:
                for key, item in value.items():
                    normalized[_controlled_string(key)] = _json_compatible(
                        item,
                        depth=depth + 1,
                        seen=active_ids,
                    )
            except Exception:
                return _controlled_string(value)
            return normalized
        if isinstance(value, (list, tuple, set, frozenset)):
            try:
                return [
                    _json_compatible(item, depth=depth + 1, seen=active_ids)
                    for item in value
                ]
            except Exception:
                return _controlled_string(value)
        return _controlled_string(value)
    except Exception:
        return _controlled_string(value)
    finally:
        active_ids.discard(value_id)


class OtelCallbackHandler:
    """Bundle of async callback handlers that emit OTel spans / events."""

    def __init__(
        self,
        config: ObservabilityConfig,
        *,
        tracer: Tracer | None = None,
    ) -> None:
        self._config = config
        self._injected_tracer = tracer
        self._pending_model_request_spans: dict[str, Span] = {}
        self._pending_model_request_spans_lock = threading.Lock()

    def _tracer(self) -> Tracer:
        if self._injected_tracer is not None:
            return self._injected_tracer
        return trace.get_tracer(_TRACER_NAME)

    def context_window_messages(self, messages: Any) -> list[dict[str, Any]]:
        """Return *messages* in the canonical form a context window commit states.

        The same identity and redaction rules as a model request's commit
        apply, so a window stated from the context engine directly (after a
        compaction, say) joins the chain the next request's commit continues:
        occurrence ids come from each message's ``context_message_id``.

        Args:
            messages: Context-engine messages, objects or dicts.

        Returns:
            One canonical trajectory message per input message.
        """
        return self._trajectory_messages(
            messages,
            occurrence_ids=self._message_occurrence_ids(messages),
            source_metadata=(),
        )

    def record_request_input(self, span: Span, messages: Any) -> None:
        """Record a model request's messages on an inference span.

        Writes the same standard input attributes a framework model call gets
        (``gen_ai.system_instructions`` / ``gen_ai.input.messages``, message
        provenance and count), for hosts that observe a request made outside
        the framework model client, such as a third-party harness.

        Args:
            span: The recording inference span.
            messages: Request messages, objects or dicts, system entries first.
        """
        normalized = self._normalize_messages(messages)
        span.set_attribute(OJ_REQUEST_MESSAGE_COUNT, len(normalized))
        self._record_input_message_provenance(span, normalized)
        self._record_standard_structured_input(span, normalized)

    def record_response_output(self, span: Span, message: Any) -> None:
        """Record a model reply on an inference span as ``gen_ai.output.messages``.

        Args:
            span: The recording inference span.
            message: The assistant message, an object or a dict carrying
                ``content`` / ``reasoning_content`` / ``tool_calls``.
        """
        self._record_structured_output(span, message)

    @staticmethod
    def _get_parent_context_for_llm_tool() -> Any:
        """Resolve parent context for LLM/tool span creation.

        Returns None when no valid parent span exists — callers must
        skip span creation in that case rather than attaching to the
        root context, which would produce orphan spans outside the
        active trace.
        """
        iteration_span = get_current_agent_span()
        tool_span = get_current_tool_span()
        root_for_scope = get_root_span()
        is_single_agent_trace = bool(
            root_for_scope is not None
            and root_for_scope.attributes.get(OJ_TRACE_ROOT)
        )
        if (
            is_single_agent_trace
            and tool_span is not None
            and tool_span.is_recording()
        ):
            # Pick the structurally deeper active scope. During ordinary tool
            # execution the tool hangs under the current agent, while a
            # dispatched sub-agent hangs under that tool and becomes deeper.
            agent_is_below_tool = (
                iteration_span is not None
                and iteration_span.is_recording()
                and iteration_span.parent is not None
                and iteration_span.parent.span_id == tool_span.context.span_id
            )
            if not agent_is_below_tool:
                return set_span_in_context(tool_span, otel_context.get_current())
        if iteration_span is not None:
            if iteration_span.is_recording():
                return set_span_in_context(iteration_span, otel_context.get_current())
            else:
                logger.warning(
                    "otel: _get_parent_context - agent span ENDED name={} "
                    "trace_id={:032x} span_id={:016x}",
                    iteration_span.name,
                    iteration_span.context.trace_id,
                    iteration_span.context.span_id,
                )

        root_span = get_root_span()
        if root_span is not None:
            if root_span.is_recording():
                logger.debug(
                    "otel: _get_parent_context - fallback to root span name={} "
                    "trace_id={:032x} span_id={:016x}",
                    root_span.name,
                    root_span.context.trace_id,
                    root_span.context.span_id,
                )
                return set_span_in_context(root_span, otel_context.get_current())
            else:
                logger.warning(
                    "otel: _get_parent_context - root span ENDED name={} "
                    "trace_id={:032x} span_id={:016x}",
                    root_span.name,
                    root_span.context.trace_id,
                    root_span.context.span_id,
                )

        logger.debug("otel: no valid parent span for LLM/tool — skipping span creation")
        return None

    # ------------------------------------------------------------------
    # LLM
    # ------------------------------------------------------------------

    async def on_llm_invoke_input(self, *args: Any, **kwargs: Any) -> None:
        try:
            self._open_llm_span(kwargs)
        except Exception as exc:
            logger.exception("otel: on_llm_invoke_input failed: {}", exc)

    async def on_llm_stream_input(self, *args: Any, **kwargs: Any) -> None:
        try:
            self._open_llm_span(kwargs, is_streaming=True)
        except Exception as exc:
            logger.exception("otel: on_llm_stream_input failed: {}", exc)

    async def on_llm_input(self, *args: Any, **kwargs: Any) -> None:
        """Enrich the open span with the provider-normalized request.

        ``LLM_*_INPUT`` opens the span before the model client normalizes its
        request. The provider's existing ``LLM_INPUT`` event is therefore the
        authoritative source for the additive structured request fields. It
        never closes or replaces the span and leaves all legacy indexed fields
        untouched.
        """
        try:
            span = get_current_llm_span()
            state = getattr(span, "otel_llm_state", None) if span else None
            if state is None or not state.span.is_recording():
                return
            messages = kwargs.get("messages")
            if messages and not state.context_window_committed:
                provider_messages = self._normalize_messages(messages)
                if len(provider_messages) == len(state.message_occurrence_ids):
                    self._record_standard_structured_input(state.span, provider_messages)
                    trajectory_messages = self._trajectory_messages(
                        provider_messages,
                        occurrence_ids=state.message_occurrence_ids,
                        source_metadata=state.message_metadata,
                    )
                else:
                    trajectory_messages = [dict(item) for item in state.initial_trajectory_messages]
                publish_span_snapshot(state.span, "attributes")
                emit_context_window_commit(
                    tracer=self._tracer(),
                    llm_span=state.span,
                    messages=trajectory_messages,
                    request_purpose=state.request_purpose,
                )
                state.context_window_committed = True
        except Exception as exc:
            logger.warning("otel: on_llm_input failed: {}", exc)

    async def on_llm_request_dispatched(self, *args: Any, **kwargs: Any) -> None:
        """Record one compact span for an actual agent-hint provider request."""
        span: Span | None = None
        keep_open = False
        try:
            if is_llm_observation_suppressed():
                return
            request_body = kwargs.get("request_body")
            if not isinstance(request_body, Mapping):
                return
            agent_hint = request_body.get("agent_hint")
            if not isinstance(agent_hint, Mapping):
                return

            current = get_current_llm_span()
            state = getattr(current, "otel_llm_state", None) if current else None
            inference_span = state.span if state is not None and state.span.is_recording() else None
            parent_ctx = (
                set_span_in_context(inference_span, otel_context.get_current())
                if inference_span is not None
                else self._get_parent_context_for_llm_tool()
            )
            model_name = str(request_body.get("model") or kwargs.get("model_name") or "").strip()
            span = self._tracer().start_span(
                name="agent_hint request",
                kind=SpanKind.CLIENT,
                context=parent_ctx,
            )
            if not span.is_recording():
                return
            span.set_attribute(OJ_TRAJECTORY_SCHEMA_VERSION, TRAJECTORY_SPAN_SCHEMA_VERSION)
            span.set_attribute(OJ_TRAJECTORY_RECORD_KIND, "model_request")
            span.set_attribute(GEN_AI_OPERATION_NAME, "chat")
            span.set_attribute(GEN_AI_REQUEST_STREAM, bool(request_body.get("stream", False)))
            if model_name:
                span.set_attribute(GEN_AI_REQUEST_MODEL, model_name)
            raw_provider = kwargs.get("model_provider")
            provider_name = str(getattr(raw_provider, "value", raw_provider) or "").strip().lower()
            if provider_name:
                span.set_attribute(GEN_AI_PROVIDER_NAME, provider_name)

            body_json = json.dumps(
                _json_compatible(request_body),
                ensure_ascii=False,
                separators=(",", ":"),
            )
            span.set_attribute(OJ_MODEL_REQUEST_BODY, body_json)
            context_management = agent_hint.get("context_management")
            management = bool(
                isinstance(context_management, Mapping)
                and context_management.get("manage_request") is True
            )
            span.set_attribute(OJ_MODEL_REQUEST_MANAGEMENT, management)

            if inference_span is not None:
                self._copy_correlation_attributes(inference_span, span)
                input_ref = {
                    "request_id": inference_span.attributes.get(OJ_REQUEST_ID),
                    "inference_id": inference_span.attributes.get(OJ_INFERENCE_ID),
                }
                input_ref = {key: value for key, value in input_ref.items() if value}
                if input_ref:
                    span.set_attribute(
                        OJ_MODEL_REQUEST_INPUT_REF,
                        json.dumps(input_ref, ensure_ascii=False, separators=(",", ":")),
                    )
            else:
                self._propagate_session_context(span, include_additive=True)
                turn_number = agent_hint.get("turn_num")
                if isinstance(turn_number, int) and not isinstance(turn_number, bool) and turn_number > 0:
                    span.set_attribute(OJ_TURN_NUMBER, turn_number)

            session_id = str(
                span.attributes.get(GEN_AI_CONVERSATION_ID)
                or agent_hint.get("session_id")
                or get_current_session_id()
                or ""
            )
            if session_id:
                span.set_attribute(GEN_AI_CONVERSATION_ID, session_id)
            span.set_attribute(
                OJ_MODEL_REQUEST_DISPATCH_SEQUENCE,
                self._next_model_request_dispatch_sequence(session_id),
            )
            dispatch_id = str(kwargs.get("dispatch_id") or "").strip()
            if management and dispatch_id:
                with self._pending_model_request_spans_lock:
                    previous = self._pending_model_request_spans.pop(dispatch_id, None)
                    self._pending_model_request_spans[dispatch_id] = span
                if previous is not None and previous.is_recording():
                    previous.set_status(Status(StatusCode.ERROR, "duplicate dispatch id"))
                    previous.end()
                keep_open = True
        except Exception as exc:
            logger.warning("otel: on_llm_request_dispatched failed: {}", exc)
        finally:
            if not keep_open and span is not None and span.is_recording():
                span.end()

    async def on_llm_request_completed(self, *args: Any, **kwargs: Any) -> None:
        """Close the management-request span opened at provider dispatch."""
        dispatch_id = str(kwargs.get("dispatch_id") or "").strip()
        if not dispatch_id:
            return
        with self._pending_model_request_spans_lock:
            span = self._pending_model_request_spans.pop(dispatch_id, None)
        if span is None or not span.is_recording():
            return
        try:
            succeeded = kwargs.get("op_status") is True
            span.set_attribute(OJ_MODEL_REQUEST_OPERATION_STATUS, succeeded)
            if succeeded:
                span.set_status(Status(StatusCode.OK))
            else:
                reason = redact_error_summary(
                    kwargs.get("fail_reason") or "provider reported management failure",
                    self._config,
                )
                span.set_attribute(OJ_MODEL_REQUEST_FAILURE_REASON, reason)
                span.set_status(Status(StatusCode.ERROR, reason))
        except Exception as exc:
            logger.warning("otel: on_llm_request_completed failed: {}", exc)
            span.set_status(Status(StatusCode.ERROR, "failed to record management result"))
        finally:
            span.end()

    async def on_llm_stream_output(self, *args: Any, **kwargs: Any) -> Any:
        try:
            span = get_current_llm_span()
            state = getattr(span, "otel_llm_state", None) if span else None

            if state is None or not state.span.is_recording():
                return kwargs.get("result")

            chunk = kwargs.get("result")
            if isinstance(chunk, AssistantMessageChunk) and chunk.carries_only_stream_events():
                # Typed stream updates alone (the caller asked for them) are no model output:
                # no chunk time, no stream frame, no response attributes.
                return chunk
            now_ns = time.monotonic_ns()
            if state.first_chunk_ns is None:
                state.first_chunk_ns = now_ns
                ttfc_ms = (state.first_chunk_ns - state.start_ns) / 1_000_000.0
                state.span.set_attribute(GEN_AI_RESPONSE_TIME_TO_FIRST_CHUNK, ttfc_ms / 1000.0)
            state.last_chunk_ns = now_ns
            # The first chunk may be pure framing (a role-only delta sent before
            # prefill finishes); time to first token waits for real output.
            if isinstance(chunk, AssistantMessageChunk) and chunk.carries_output_token():
                if state.first_token_ns is None:
                    state.first_token_ns = now_ns
                    state.span.set_attribute(
                        OJ_GEN_AI_RESPONSE_TIME_TO_FIRST_TOKEN_MS,
                        (now_ns - state.start_ns) / 1_000_000.0,
                    )
                state.last_token_ns = now_ns
            delta = _coerce_message_content(_message_content(chunk))
            reasoning_chunk = str(getattr(chunk, "reasoning_content", "") or "")
            if reasoning_chunk:
                # Record reasoning timing from chunk callbacks. SDK chunks have
                # no timestamps, so monotonic_ns here is the best available point.
                now_ns = time.monotonic_ns()
                if state.reasoning_first_ns is None:
                    state.reasoning_first_ns = now_ns
                    state.reasoning_start_wall_ns = time.time_ns()
                state.reasoning_last_ns = now_ns
            if state.span.is_recording():
                self._record_stream_event(state, chunk, delta, reasoning_chunk)
            self._maybe_record_response_attrs(state, chunk)
        except Exception as exc:
            logger.warning("otel: on_llm_stream_output failed: {}", exc)
        return kwargs.get("result")

    async def on_llm_response_started(self, *args: Any, **kwargs: Any) -> None:
        """Record time to first byte and SDK retries when response headers arrive."""
        try:
            span = get_current_llm_span()
            state = getattr(span, "otel_llm_state", None) if span else None
            if state is None or not state.span.is_recording() or state.response_started_ns is not None:
                return
            state.response_started_ns = time.monotonic_ns()
            state.span.set_attribute(
                OJ_GEN_AI_RESPONSE_TIME_TO_FIRST_BYTE_MS,
                (state.response_started_ns - state.start_ns) / 1_000_000.0,
            )
            retry_count = kwargs.get("retry_count")
            if isinstance(retry_count, int) and not isinstance(retry_count, bool):
                state.span.set_attribute(OJ_REQUEST_RETRY_COUNT, retry_count)
        except Exception as exc:
            logger.warning("otel: on_llm_response_started failed: {}", exc)

    async def on_llm_route(self, *args: Any, route_metadata: dict | None = None, **kwargs: Any) -> None:
        """Name the model a model-group request was routed to on its open span.

        The span opens before the router picks a deployment, so it starts out
        as the logical ``"*"`` model and records an input whose prompt still
        holds the routed-model placeholder. Two events name the route, both
        inside the same call: ``LLM_ROUTE_ATTEMPT`` when a request is sent to
        a route (``status="sending"``, success or not) and ``LLM_ROUTE`` once
        a route answered. Rename the span and its request model to the route,
        record the group and route, and fill the placeholder in the recorded
        input exactly as that request received it -- so a request that failed
        before answering, and every failover attempt, shows the model it
        actually went to.
        """
        try:
            span = get_current_llm_span()
            state = getattr(span, "otel_llm_state", None) if span else None
            if state is None or not state.span.is_recording() or not isinstance(route_metadata, dict):
                return
            group_id = str(route_metadata.get("model_group_id") or "").strip()
            if group_id:
                state.span.set_attribute(OJ_MODEL_GROUP_ID, group_id)
            model_name = str(route_metadata.get("model_name") or "").strip()
            if not model_name:
                return
            state.span.update_name(f"chat {model_name}")
            state.span.set_attribute(GEN_AI_REQUEST_MODEL, model_name)
            route_id = str(route_metadata.get("route_id") or "").strip()
            if route_id:
                state.span.set_attribute(OJ_MODEL_GROUP_ROUTE_ID, route_id)
            routed_model = str(route_metadata.get("routed_model") or "").strip()
            if not routed_model:
                return
            self._fill_routed_model_in_input(state, routed_model)
        except Exception as exc:
            logger.warning("otel: on_llm_route failed: {}", exc)

    @staticmethod
    def _fill_routed_model_in_input(state: LlmSpanState, routed_model: str) -> None:
        """Fill the routed-model placeholder in the span's recorded input.

        Covers both places a prompt is recorded: the input messages and, for
        providers that send dynamic context as system text, the system
        instructions; exporters (e.g. Langfuse) derive their input from these.
        Always fills from the input as first recorded, so each attempt states
        what that attempt's request said.

        The attributes may hold sequence references rather than content; the
        placeholder lives in the content, so a stated reference is materialized
        before matching, and the filled value is registered as its own
        sequence -- a fill changes content, hence the chain that addresses it.
        """
        if state.routed_input_original is None:
            attributes = getattr(state.span, "attributes", None) or {}
            recorded = {}
            for key in (GEN_AI_INPUT_MESSAGES, GEN_AI_SYSTEM_INSTRUCTIONS):
                value = attributes.get(key)
                if isinstance(value, str):
                    recorded[key] = materialize_stated_value(value)
            state.routed_input_original = {
                key: value
                for key, value in recorded.items()
                if isinstance(value, str) and has_routed_model_placeholder(value)
            }
        for key, value in state.routed_input_original.items():
            _set_sequence_addressed_attribute(state.span, key, fill_routed_model(value, routed_model))

    async def on_llm_output(self, *args: Any, **kwargs: Any) -> None:
        """Apply provider output facts and preserve the legacy terminal event.

        Calls routed through ``Model`` have dedicated terminal events, so their
        provider ``LLM_OUTPUT`` only enriches the still-open span. Legacy
        callback integrations that explicitly opened a span through
        ``LLM_INVOKE_INPUT``/``LLM_STREAM_INPUT`` treated this event as
        terminal; they retain that behavior when no unified lifecycle scope
        is active. Calling a raw provider client without an opening event is
        not a public observed entry point.
        """
        state = None
        try:
            span = get_current_llm_span()
            state = getattr(span, "otel_llm_state", None) if span else None
            if state is None:
                logger.debug("otel: on_llm_output — no open LLM span to enrich")
                return
            if not state.span.is_recording():
                logger.debug("otel: on_llm_output — span already ended")
                return
            usage_from_trigger = kwargs.get("usage")
            if usage_from_trigger is not None:
                self._record_usage_attrs(state, usage_from_trigger, skip_existing=True)

            if expects_unified_llm_completion():
                return

            # Legacy manually-opened callback path: LLM_OUTPUT remains terminal.
            popped = pop_current_llm_span()
            state = getattr(popped, "otel_llm_state", None) if popped else None
            if state is None or not state.span.is_recording():
                return

            response = kwargs.get("response")
            completion_text = str(response or "")
            reasoning_text = str(kwargs.get("reasoning_content") or "")
            if not reasoning_text and response is not None and not isinstance(response, str):
                reasoning_text = str(getattr(response, "reasoning_content", "") or "")

            self._finalize_llm_span_output(
                state,
                completion_text,
                reasoning_text,
                response=response,
                usage=usage_from_trigger,
            )
        except BaseException as exc:
            if isinstance(exc, Exception):
                logger.warning("otel: on_llm_output failed: {}", exc)
            if state is not None:
                try:
                    if state.span.is_recording():
                        state.span.set_status(
                            Status(StatusCode.ERROR, f"on_llm_output failed: {exc}")
                        )
                        state.span.end()
                except Exception as cleanup_exc:
                    logger.warning(
                        "otel: on_llm_output cleanup also failed: {}",
                        cleanup_exc,
                    )
            if not isinstance(exc, Exception):
                raise

    async def on_llm_stream_completed(self, *args: Any, **kwargs: Any) -> Any:
        """Close one naturally exhausted stream with its accumulated result."""
        state = None
        try:
            span = pop_current_llm_span()
            state = getattr(span, "otel_llm_state", None) if span else None
            if state is None:
                return kwargs.get("result")
            self._close_llm_span(state, kwargs.get("result"))
        except BaseException as exc:
            if isinstance(exc, Exception):
                logger.warning("otel: on_llm_stream_completed failed: {}", exc)
            if state is not None:
                try:
                    if state.span.is_recording():
                        state.span.set_status(
                            Status(StatusCode.ERROR, f"on_llm_stream_completed failed: {exc}")
                        )
                        state.span.end()
                except Exception as cleanup_exc:
                    logger.warning(
                        "otel: on_llm_stream_completed cleanup also failed: {}",
                        cleanup_exc,
                    )
            if not isinstance(exc, Exception):
                raise
        return kwargs.get("result")

    async def on_llm_invoke_output(self, *args: Any, **kwargs: Any) -> Any:
        state = None
        try:
            # Peek first to check if it's streaming (leave to the unified
            # LLM_STREAM_COMPLETED event).
            span_peek = get_current_llm_span()
            state_peek = getattr(span_peek, "otel_llm_state", None) if span_peek else None
            if state_peek is None:
                return kwargs.get("result")
            if state_peek.is_streaming:
                return kwargs.get("result")
            # Non-streaming: pop and close
            span = pop_current_llm_span()
            state = getattr(span, "otel_llm_state", None) if span else None
            if state is None:
                return kwargs.get("result")
            response = kwargs.get("result")
            self._close_llm_span(state, response)
        except BaseException as exc:
            if isinstance(exc, Exception):
                logger.warning("otel: on_llm_invoke_output failed: {}", exc)
            if state is not None:
                try:
                    if state.span.is_recording():
                        state.span.set_status(Status(StatusCode.ERROR, f"on_llm_invoke_output failed: {exc}"))
                        state.span.end()
                except Exception as cleanup_exc:
                    logger.warning("otel: on_llm_invoke_output cleanup also failed: {}", cleanup_exc)
            if not isinstance(exc, Exception):
                raise
        return kwargs.get("result")

    async def on_llm_call_error(self, *args: Any, **kwargs: Any) -> None:
        state = None
        try:
            span = pop_current_llm_span()
            state = getattr(span, "otel_llm_state", None) if span else None

            if state is None:
                return

            if not state.span.is_recording():
                return

            if state.span.is_recording():
                record_span_error(
                    state.span,
                    exception=kwargs.get("error") or kwargs.get("exception"),
                    error_message=kwargs.get("error_message"),
                    default="llm call error",
                    config=self._config,
                )
        except BaseException as exc:
            if isinstance(exc, Exception):
                logger.exception("otel: on_llm_call_error failed: {}", exc)
            if state is not None:
                try:
                    if state.span.is_recording():
                        state.span.set_status(Status(StatusCode.ERROR, "llm call error"))
                        state.span.end()
                except Exception as cleanup_exc:
                    logger.warning("otel: on_llm_call_error cleanup also failed: {}", cleanup_exc)
            if not isinstance(exc, Exception):
                raise

    # ------------------------------------------------------------------
    # Tool
    # ------------------------------------------------------------------

    async def on_tool_call_started(self, *args: Any, **kwargs: Any) -> None:
        """Open a tool span with explicit parent context."""
        try:
            tool_name = str(kwargs.get("tool_name") or "unknown")
            tool_id = kwargs.get("tool_id")
            inputs = kwargs.get("inputs")

            authoritative = self._matching_authoritative_tool_span(tool_name, tool_id)
            if authoritative is None and tool_spans_suppressed(tool_name):
                # The caller records this call in its own lane; a span here
                # would state it a second time, under whichever agent owns
                # this context rather than under the one that called it.
                return
            if authoritative is not None:
                if tool_id is not None:
                    authoritative.set_attribute(OJ_TOOL_RESOURCE_ID, str(tool_id))
                raw_input = self._serialize_tool_inputs(inputs)
                redacted_input = redact_prompt(raw_input, self._config)
                authoritative.set_attribute(GEN_AI_TOOL_CALL_ARGUMENTS, redacted_input)
                publish_span_snapshot(authoritative, "attributes")
                return

            parent_ctx = self._get_parent_context_for_llm_tool()
            if parent_ctx is None:
                return

            span = self._tracer().start_span(
                name=f"execute_tool {tool_name}",
                kind=SpanKind.INTERNAL,
                context=parent_ctx,
            )
            span.set_attribute(GEN_AI_OPERATION_NAME, "execute_tool")
            span.set_attribute(OJ_TRAJECTORY_SCHEMA_VERSION, TRAJECTORY_SPAN_SCHEMA_VERSION)
            span.set_attribute(OJ_TRAJECTORY_RECORD_KIND, "tool")
            span.set_attribute(GEN_AI_TOOL_NAME, tool_name)
            if tool_id is not None:
                span.set_attribute(OJ_TOOL_RESOURCE_ID, str(tool_id))
            raw_input = self._serialize_tool_inputs(inputs)
            redacted_input = redact_prompt(raw_input, self._config)
            span.set_attribute(GEN_AI_TOOL_CALL_ARGUMENTS, redacted_input)
            self._propagate_session_context(span)
            self._stamp_parent_member_name(span)
            push_tool_span(tool_name, span)
            publish_span_snapshot(span, "attributes")
        except Exception as exc:
            logger.warning("otel: on_tool_call_started failed: {}", exc)

    async def on_tool_call_finished(self, *args: Any, **kwargs: Any) -> Any:
        try:
            tool_name = str(kwargs.get("tool_name") or "unknown")
            result = kwargs.get("result")
            tool_id = kwargs.get("tool_id")
            authoritative = self._matching_authoritative_tool_span(tool_name, tool_id)
            if authoritative is not None:
                serialized_output = self._serialize_tool_result(result)
                redacted = redact_completion(serialized_output, self._config)
                authoritative.set_attribute(GEN_AI_TOOL_CALL_RESULT, redacted)
                publish_span_snapshot(authoritative, "output")
                return result
            if tool_spans_suppressed(tool_name):
                # Nothing was pushed for this call, and tool spans are keyed by
                # name: popping here would end a span belonging to another call.
                return result
            span = pop_tool_span(tool_name)
            if span is None:
                return result

            if not span.is_recording():
                logger.warning(
                    "WRITE_ON_ENDED_SPAN: where=on_tool_call_finished name={} span_id={:016x}",
                    getattr(span, "name", "<no-name>"),
                    getattr(getattr(span, "context", None), "span_id", 0),
                )
                return result

            serialized_output = self._serialize_tool_result(result)
            redacted = redact_completion(serialized_output, self._config)
            span.set_attribute(GEN_AI_TOOL_CALL_RESULT, redacted)
            # A tool that returns ``success=False`` never raises, so the status
            # has to come from the result itself or the call reports OK.
            failure_reason = tool_failure_reason(result)
            if failure_reason is None:
                span.set_status(Status(StatusCode.OK))
            else:
                span.set_attribute(ERROR_TYPE, TOOL_REPORTED_FAILURE)
                span.set_status(Status(
                    StatusCode.ERROR,
                    redact_error_summary(failure_reason, self._config),
                ))
            span.end()
        except Exception as exc:
            import traceback
            logger.warning("otel: on_tool_call_finished failed: {}\n{}", exc, traceback.format_exc())
        return kwargs.get("result")

    async def on_tool_call_error(self, *args: Any, **kwargs: Any) -> None:
        try:
            tool_name = str(kwargs.get("tool_name") or "unknown")
            exc = kwargs.get("error") or kwargs.get("exception")
            tool_id = kwargs.get("tool_id")
            if self._matching_authoritative_tool_span(tool_name, tool_id) is not None:
                return
            if tool_spans_suppressed(tool_name):
                # Nothing was pushed for this call, and tool spans are keyed by
                # name: popping here would end a span belonging to another call.
                return
            span = pop_tool_span(tool_name)
            if span is None:
                return

            if not span.is_recording():
                logger.warning(
                    "WRITE_ON_ENDED_SPAN: where=on_tool_call_error name={} span_id={:016x}",
                    getattr(span, "name", "<no-name>"),
                    getattr(getattr(span, "context", None), "span_id", 0),
                )
                return

            if span.is_recording():
                if isinstance(exc, BaseException):
                    # The ability manager still hands the model a tool result
                    # for a raised call; record the same text so the span is
                    # not the one place that call looks like it returned
                    # nothing.
                    recorded_output = tool_result_for_exception(exc)
                    redacted = redact_completion(recorded_output, self._config)
                    span.set_attribute(GEN_AI_TOOL_CALL_RESULT, redacted)
                record_span_error(
                    span,
                    exception=exc,
                    error_message=kwargs.get("error_message"),
                    default="tool call error",
                    config=self._config,
                )
        except Exception as exc:
            logger.exception("otel: on_tool_call_error failed: {}", exc)

    # ------------------------------------------------------------------
    # Agent
    # ------------------------------------------------------------------

    async def on_agent_invoke_input(self, *args: Any, **kwargs: Any) -> None:
        """Handle AGENT_INVOKE_INPUT callback.

        Root span creation is owned by the host integration
        (the host owns the full lifecycle: create before invoke, close in finally).
        This callback only:
          1. Sets ContextVars (session_id)
          2. Propagates query to the root span input
        """
        try:
            inputs = args[0] if args else None
            session = kwargs.get("session")
            session_id = session.get_session_id() if session else ""

            # Extract query from inputs
            query = ""
            if isinstance(inputs, str):
                query = inputs
            elif isinstance(inputs, dict):
                query = str(inputs.get("user_input") or inputs.get("query") or "")

            # Set the generic session binding for subsequent callback events.
            if session_id:
                set_current_session_id(session_id)

            # Propagate query to the host-provided root span.
            if query:
                root_span = get_root_span(session_id=session_id) if session_id else get_root_span()
                if root_span is not None and root_span.is_recording():
                    if not root_span.attributes.get(OJ_SPAN_INPUT):
                        root_span.set_attribute(OJ_SPAN_INPUT,
                                                redact_prompt(query, self._config))
                        publish_span_snapshot(root_span, "attributes")

        except Exception as exc:
            logger.exception("otel: on_agent_invoke_input failed: {}", exc)

    async def on_agent_invoke_output(self, *args: Any, **kwargs: Any) -> Any:
        """Handle AGENT_INVOKE_OUTPUT callback.

        DO NOT close agent span here! (managed by Rail)
        Sets root span output from the FINAL invoke result — this is the
        overall agent output, distinct from per-iteration results written by
        AgentObservabilityRail.after_task_iteration.

        The attribute is recorded but not published. Streaming routes here on
        every chunk, and publishing each time rewrote the whole root span to
        restate an answer the stream frames already carry increment by
        increment. The span keeps the value and states it once, when it ends.
        """
        try:
            result = kwargs.get("result")
            if result is not None:
                session = kwargs.get("session")
                session_id = session.get_session_id() if session else None
                root_span = get_root_span(session_id=session_id) if session_id else get_root_span()
                if root_span is not None and root_span.is_recording():
                    output_text = extract_output_text(result)
                    if output_text:
                        root_span.set_attribute(
                            OJ_SPAN_OUTPUT,
                            redact_completion(output_text, self._config),
                        )
        except Exception as exc:
            logger.exception("otel: on_agent_invoke_output failed: {}", exc)
        return kwargs.get("result")

    async def on_agent_stream_input(self, *args: Any, **kwargs: Any) -> None:
        """Handle AGENT_STREAM_INPUT callback. Same logic as on_agent_invoke_input."""
        await self.on_agent_invoke_input(*args, **kwargs)

    async def on_agent_stream_output(self, *args: Any, **kwargs: Any) -> Any:
        """Handle AGENT_STREAM_OUTPUT callback. Same logic as on_agent_invoke_output."""
        return await self.on_agent_invoke_output(*args, **kwargs)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _open_llm_span(
        self,
        kwargs: dict[str, Any],
        is_streaming: bool = False,
    ) -> Span | None:
        """Open an LLM span with explicit parent context."""
        if is_llm_observation_suppressed():
            return None
        parent_ctx = self._get_parent_context_for_llm_tool()
        if parent_ctx is None:
            return None

        messages = kwargs.get("messages") or []
        model_name = str(kwargs.get("model") or self._derive_model_name(kwargs) or "").strip()
        # Identity of the request this span stands for. Everything that
        # arrives later — chunks, usage, completion, errors — is matched back
        # to the span through it, so it must be read here, while the opening
        # callback still runs inside the caller's LLM call scope.
        call_id = get_current_llm_call_id()
        span = self._tracer().start_span(
            name=f"chat {model_name}" if model_name else "chat",
            kind=SpanKind.CLIENT,
            context=parent_ctx,
        )
        span.set_attribute(OJ_INFERENCE_ID, f"{span.context.span_id:016x}")
        span.set_attribute(GEN_AI_OPERATION_NAME, "chat")
        span.set_attribute(OJ_TRAJECTORY_SCHEMA_VERSION, TRAJECTORY_SPAN_SCHEMA_VERSION)
        span.set_attribute(OJ_TRAJECTORY_RECORD_KIND, "inference")
        span.set_attribute(GEN_AI_REQUEST_STREAM, is_streaming)
        provider_name = self._derive_provider_name(kwargs)
        if provider_name:
            span.set_attribute(GEN_AI_PROVIDER_NAME, provider_name)
        if model_name and model_name.lower() != "unknown":
            span.set_attribute(GEN_AI_REQUEST_MODEL, model_name)

        for src_key, attr_key, caster in (
            ("temperature", GEN_AI_REQUEST_TEMPERATURE, float),
            ("top_p", GEN_AI_REQUEST_TOP_P, float),
            ("max_tokens", GEN_AI_REQUEST_MAX_TOKENS, int),
        ):
            value = kwargs.get(src_key)
            if value is not None:
                try:
                    span.set_attribute(attr_key, caster(value))
                except (TypeError, ValueError):
                    pass

        msg_count = len(messages)
        span.set_attribute(OJ_REQUEST_MESSAGE_COUNT, msg_count)
        self._record_input_message_provenance(span, messages)
        self._record_standard_structured_input(span, messages)

        span.set_attribute(OJ_REQUEST_NUMBER, self._next_request_number())
        observation = current_llm_observation_context()
        request_purpose = observation.purpose if observation is not None else kwargs.get("request_purpose")
        if request_purpose not in ("assistant", "compaction", "goal_assessment"):
            request_purpose = "assistant"
        span.set_attribute(OJ_REQUEST_PURPOSE, request_purpose)

        # The message count is a display fact, kept on the agent span that
        # owns this call as well as on the call itself.
        agent_span = get_current_agent_span()
        if agent_span is not None:
            agent_span.set_attribute(OJ_REQUEST_MESSAGE_COUNT, msg_count)

        tools = kwargs.get("tools")
        if tools:
            normalized_tools = _json_compatible(tools)
            # Compact separators for the same reason as the restated inputs:
            # a stated reference rebuilds verbatim only from a compact dump.
            try:
                serialized_tools = json.dumps(normalized_tools, ensure_ascii=False, separators=(",", ":"))
            except Exception:
                serialized_tools = json.dumps(_controlled_string(tools), ensure_ascii=False, separators=(",", ":"))
            _set_sequence_addressed_attribute(span, GEN_AI_TOOL_DEFINITIONS, serialized_tools)

        self._propagate_session_context(span, include_additive=True)
        if observation is not None:
            span.set_attributes(observation.attributes)
        subject_id = str(span.attributes.get(OJ_EXECUTION_SUBJECT_ID) or "")
        session_id = str(
            span.attributes.get(GEN_AI_CONVERSATION_ID)
            or get_current_session_id()
            or ""
        )
        if subject_id and session_id:
            subject_request_number = next_execution_subject_request_number(
                session_id=session_id,
                subject_id=subject_id,
            )
            span.set_attribute(
                OJ_EXECUTION_SUBJECT_REQUEST_NUMBER,
                subject_request_number,
            )
        self._stamp_parent_member_name(span)

        message_occurrence_ids = self._message_occurrence_ids(messages)
        message_metadata = tuple(_get_field(message, "metadata") for message in messages)
        initial_trajectory_messages = self._trajectory_messages(
            messages,
            occurrence_ids=message_occurrence_ids,
            source_metadata=message_metadata,
        )
        propagated_request_id = str(span.attributes.get(OJ_REQUEST_ID) or "")
        external_request_id = str(
            span.attributes.get(OJ_GATEWAY_REQUEST_ID)
            or propagated_request_id
        )
        _llm_st = LlmSpanState(
            span=span,
            start_ns=time.monotonic_ns(),
            call_id=call_id,
            gateway_request_id=external_request_id,
            propagated_request_id=propagated_request_id,
            enduser_id=str(span.attributes.get(ENDUSER_ID) or ""),
            is_streaming=is_streaming,
            request_purpose=request_purpose,
            message_occurrence_ids=message_occurrence_ids,
            message_metadata=message_metadata,
            initial_trajectory_messages=tuple(initial_trajectory_messages),
        )
        span.otel_llm_state = _llm_st  # attach state to span object (context-immune)
        self._stamp_llm_semantic_identity(_llm_st)

        tracker = get_active_span_tracker()
        if tracker is not None:
            tracker.register_llm_span(call_id, span)
        publish_span_snapshot(span, "attributes")

        logger.debug(
            "otel: _open_llm_span name=llm.call trace_id={:032x} span_id={:016x} "
            "parent_span_id={:016x} streaming={} call_id={}",
            span.context.trace_id, span.context.span_id,
            span.parent.span_id if span.parent else 0, is_streaming, call_id or "<none>",
        )
        return span

    def _close_llm_span(self, state: LlmSpanState, response: Any) -> None:
        if not state.span.is_recording():
            logger.warning(
                "WRITE_ON_ENDED_SPAN: where=_close_llm_span name={} span_id={:016x}",
                getattr(state.span, "name", "<no-name>"),
                getattr(getattr(state.span, "context", None), "span_id", 0),
            )
            return
        self._close_stream_markers(state)

        try:
            raw_content = _message_content(response)
            completion_text = _coerce_message_content(raw_content)
            reasoning_text = str(getattr(response, "reasoning_content", "") or "")

            tool_calls = getattr(response, "tool_calls", None)
            tc_json = _serialize_tool_calls(tool_calls)
            if tc_json and not isinstance(raw_content, str):
                completion_text = ""

            self._maybe_record_response_attrs(state, response)

            self._finalize_llm_span_output(
                state, completion_text, reasoning_text,
                response=response,
                usage=getattr(response, "usage_metadata", None),
            )
        except BaseException as exc:
            if isinstance(exc, Exception):
                logger.warning("otel: _close_llm_span failed: {}", exc)
            try:
                if state.span.is_recording():
                    state.span.set_status(Status(StatusCode.ERROR, f"_close_llm_span failed: {exc}"))
                    state.span.end()
            except Exception as cleanup_exc:
                logger.warning("otel: _close_llm_span cleanup also failed: {}", cleanup_exc)
            if not isinstance(exc, Exception):
                raise

    def _finalize_llm_span_output(
        self,
        state: LlmSpanState,
        completion_text: str,
        reasoning_text: str = "",
        *,
        response: Any = None,
        usage: Any = None,
    ) -> None:
        """Shared: set completion/output attrs, reasoning sub-span, close LLM span.

        Called by both ``_close_llm_span`` (non-streaming) and
        ``on_llm_output`` (streaming final) to avoid ~130 lines of
        duplicated output assembly.

        The main llm.call span is always ended (even on error) so the
        span never becomes an orphan.  The reasoning sub-span is
        best-effort and created after the main span is safely closed.
        """
        try:
            self._record_structured_output(
                state.span,
                response,
                fallback_text=completion_text,
            )
            self._record_response_details(state, response)
            total_latency_ms = (time.monotonic_ns() - state.start_ns) / 1_000_000.0
            state.span.set_attribute(OJ_GEN_AI_RESPONSE_TOTAL_LATENCY_MS, total_latency_ms)
        finally:
            # Always end the main llm.call span — even if attribute setting
            # above threw, the span must not become an orphan.
            if state.span.is_recording():
                self._stamp_llm_semantic_identity(state)
                state.span.set_status(Status(StatusCode.OK))
                state.span.end()

        # Reasoning sub-span (best-effort; created after the main span is
        # safely closed so a failure here never orphans the main span).
        if reasoning_text:
            try:
                # Manual span lifecycle: start_time = wall-clock at the first
                # reasoning chunk; end_time = start + measured duration. finalize
                # runs long after the last chunk, so a default start would exceed
                # end_time and collapse duration to 0.
                reasoning_first_ns = state.reasoning_first_ns
                reasoning_last_ns = state.reasoning_last_ns
                reasoning_start_wall_ns = state.reasoning_start_wall_ns
                has_timing = (
                    reasoning_first_ns is not None
                    and reasoning_last_ns is not None
                    and reasoning_start_wall_ns is not None
                )
                # Without chunks there is nothing to measure: a non-streaming
                # call returns reasoning and answer together. Anchor the span at
                # the start of its llm.call — where the reasoning happened —
                # instead of letting it default to finalize time, which parks a
                # zero-length span at the *end* of the call, after the answer it
                # preceded.
                call_start_wall_ns = getattr(state.span, "start_time", None)
                if has_timing:
                    start_kwarg: dict[str, Any] = {"start_time": reasoning_start_wall_ns}
                elif call_start_wall_ns is not None:
                    start_kwarg = {"start_time": call_start_wall_ns}
                else:
                    start_kwarg = {}
                reasoning_span = self._tracer().start_span(
                    name="llm.reasoning",
                    context=set_span_in_context(state.span),
                    **start_kwarg,
                )
                redacted_reasoning = redact_completion(reasoning_text, self._config)
                reasoning_span.set_attribute(
                    GEN_AI_OUTPUT_MESSAGES,
                    json.dumps(
                        [{
                            "role": "reasoning",
                            "parts": [{"type": "text", "content": redacted_reasoning}],
                        }],
                        ensure_ascii=False,
                    ),
                )
                reasoning_span.set_attribute(GEN_AI_OPERATION_NAME, "chat")
                reasoning_span.set_attribute(OJ_TRAJECTORY_SCHEMA_VERSION, TRAJECTORY_SPAN_SCHEMA_VERSION)
                reasoning_span.set_attribute(OJ_TRAJECTORY_RECORD_KIND, "reasoning")
                self._copy_correlation_attributes(state.span, reasoning_span)
                # Mirror reasoning_tokens onto the reasoning span (also on the
                # parent llm.call span via _record_usage_attrs). Read straight
                # from the usage object — never compute it.
                rt = getattr(usage, "reasoning_tokens", 0) or 0
                if rt:
                    reasoning_span.set_attribute(GEN_AI_USAGE_REASONING_OUTPUT_TOKENS, int(rt))
                self._stamp_parent_member_name(reasoning_span)
                reasoning_span.set_status(Status(StatusCode.OK))
                if has_timing:
                    dur_ns = reasoning_last_ns - reasoning_first_ns  # type: ignore[operator]
                    reasoning_span.set_attribute(
                        OJ_GEN_AI_REASONING_DURATION_MS,
                        dur_ns / 1_000_000.0,
                    )
                    reasoning_span.end(end_time=reasoning_start_wall_ns + dur_ns)  # type: ignore[operator]
                else:
                    # No duration attribute: none was measured, and a zero is a
                    # measurement. The reason is recorded instead.
                    reasoning_span.set_attribute(
                        OJ_GEN_AI_REASONING_TIMING, OJ_GEN_AI_REASONING_TIMING_UNMEASURED
                    )
                    reasoning_span.end(end_time=call_start_wall_ns)
            except Exception as exc:
                logger.warning("otel: _finalize_llm_span_output reasoning span failed: {}", exc)

    @staticmethod
    def _stamp_llm_semantic_identity(state: LlmSpanState) -> None:
        """Keep inference identity after bounded-attribute FIFO eviction."""
        span = state.span
        if state.call_id:
            span.set_attribute(OJ_REQUEST_ID, state.call_id)
            span.set_attribute(OJ_LLM_REQUEST_ID, state.call_id)
        elif state.propagated_request_id:
            span.set_attribute(OJ_REQUEST_ID, state.propagated_request_id)
        if state.gateway_request_id:
            span.set_attribute(OJ_GATEWAY_REQUEST_ID, state.gateway_request_id)
        if state.enduser_id:
            span.set_attribute(ENDUSER_ID, state.enduser_id)
        span.set_attribute(OJ_INFERENCE_ID, f"{span.context.span_id:016x}")
        span.set_attribute(GEN_AI_OPERATION_NAME, "chat")
        span.set_attribute(OJ_TRAJECTORY_SCHEMA_VERSION, TRAJECTORY_SPAN_SCHEMA_VERSION)
        span.set_attribute(OJ_TRAJECTORY_RECORD_KIND, "inference")
        span.set_attribute(GEN_AI_REQUEST_STREAM, state.is_streaming)

    @staticmethod
    def _record_usage_attrs(state: LlmSpanState, usage: Any, *, skip_existing: bool = False) -> None:
        """Record current OpenTelemetry GenAI token and model attributes.

        Input/output totals stay as reported by the provider. Cache and
        reasoning counts are breakdowns included in those totals, as required
        by the GenAI semantic conventions; no backend-specific carve-out is
        applied to standard fields.

        Args:
            state: Span state for the LLM call being recorded.
            usage: Provider usage metadata.
            skip_existing: Leave an attribute already written by an earlier
                trigger untouched.
        """
        if usage is None:
            return
        cache_read_raw = getattr(usage, "cache_read_tokens", None)
        cache_read_tokens = (
            max(int(cache_read_raw), 0)
            if cache_read_raw is not None
            else None
        )
        raw_usage = (
            (int(getattr(usage, "input_tokens", 0) or 0), GEN_AI_USAGE_INPUT_TOKENS),
            (int(getattr(usage, "output_tokens", 0) or 0), GEN_AI_USAGE_OUTPUT_TOKENS),
            (
                int(getattr(usage, "reasoning_tokens", 0) or 0),
                GEN_AI_USAGE_REASONING_OUTPUT_TOKENS,
            ),
        )
        for value, dst_attr in raw_usage:
            if not (skip_existing and dst_attr in state.span.attributes):
                state.span.set_attribute(dst_attr, value)
        if cache_read_tokens is not None and not (
            skip_existing and GEN_AI_USAGE_CACHE_READ_INPUT_TOKENS in state.span.attributes
        ):
            state.span.set_attribute(
                GEN_AI_USAGE_CACHE_READ_INPUT_TOKENS,
                cache_read_tokens,
            )
        cache_write_tokens = getattr(usage, "cache_write_tokens", None)
        if cache_write_tokens is not None and not (
            skip_existing and GEN_AI_USAGE_CACHE_WRITE_INPUT_TOKENS in state.span.attributes
        ):
            state.span.set_attribute(
                GEN_AI_USAGE_CACHE_WRITE_INPUT_TOKENS,
                max(int(cache_write_tokens), 0),
            )

        for value, dst_attr in (
            (float(getattr(usage, "input_cost", 0) or 0), OJ_GEN_AI_USAGE_INPUT_COST),
            (float(getattr(usage, "output_cost", 0) or 0), OJ_GEN_AI_USAGE_OUTPUT_COST),
            (float(getattr(usage, "total_cost", 0) or 0), OJ_GEN_AI_USAGE_TOTAL_COST),
        ):
            if value and not (skip_existing and dst_attr in state.span.attributes):
                state.span.set_attribute(dst_attr, value)

        raw_output_tokens = int(getattr(usage, "output_tokens", 0) or 0)
        # Measure between token-carrying chunks: a framing-only first chunk
        # would otherwise fold the wait for the first token into decode time.
        has_token_window = (
            state.first_token_ns is not None
            and state.last_token_ns is not None
            and state.last_token_ns >= state.first_token_ns
        )
        if raw_output_tokens > 1 and has_token_window:
            tpot_ms = (
                (state.last_token_ns - state.first_token_ns)
                / (raw_output_tokens - 1)
                / 1_000_000.0
            )
            if not (skip_existing and OJ_GEN_AI_RESPONSE_TPOT_MS in state.span.attributes):
                state.span.set_attribute(OJ_GEN_AI_RESPONSE_TPOT_MS, tpot_ms)
        model_name = getattr(usage, "model_name", "")
        if model_name and not (skip_existing and state.span.attributes.get(GEN_AI_RESPONSE_MODEL)):
            state.span.set_attribute(GEN_AI_RESPONSE_MODEL, str(model_name))

    def _maybe_record_response_attrs(self, state: LlmSpanState, response: Any) -> None:
        """Record usage and finish_reason carried by a response or chunk."""
        if response is None:
            return
        usage = getattr(response, "usage_metadata", None)
        if usage is not None:
            self._record_usage_attrs(state, usage, skip_existing=False)
        finish_reason = getattr(response, "finish_reason", None)
        if finish_reason and finish_reason != "null":
            state.span.set_attribute(GEN_AI_RESPONSE_FINISH_REASONS, [str(finish_reason)])

    def _record_stream_event(
        self,
        state: LlmSpanState,
        chunk: Any,
        text_delta: str,
        reasoning_delta: str,
    ) -> None:
        """Send one stream frame and keep the span's phase markers current.

        The frame itself leaves on the stream-frame channel. The span keeps
        only phase markers, because its event list is a bounded ring that
        evicts the oldest entry -- putting frames there lost the start of
        every long answer.
        """
        sequence = state.stream_event_sequence
        state.stream_event_sequence += 1
        kind, text, tool_call_id, tool_name, arguments_delta = self._stream_frame_fields(
            chunk,
            text_delta,
            reasoning_delta,
        )
        self._publish_stream_frame(
            state,
            sequence=sequence,
            kind=kind,
            text=text,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            arguments_delta=arguments_delta,
        )
        self._advance_stream_phase(
            state,
            sequence=sequence,
            kind=kind,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
        )

    def _stream_frame_fields(
        self,
        chunk: Any,
        text_delta: str,
        reasoning_delta: str,
    ) -> tuple[str, str | None, str | None, str | None, str | None]:
        """Resolve one streaming callback into the fields of a frame.

        Returns:
            The frame kind, its text, tool call id, tool name and tool
            argument increment; every field but the kind is None when this
            kind does not carry it.
        """
        tool_calls = _get_field(chunk, "tool_calls") or []
        usage = _get_field(chunk, "usage_metadata")
        if reasoning_delta:
            redacted = redact_completion(reasoning_delta, self._config)
            return "reasoning-delta", redacted, None, None, None
        if tool_calls:
            tool_call = tool_calls[0]
            tool_id = _get_field(tool_call, "id")
            tool_name = _get_field(tool_call, "name")
            arguments = _get_field(tool_call, "arguments")
            arguments_delta = None
            if arguments not in (None, ""):
                arguments_delta = redact_completion(
                    _coerce_message_content(arguments),
                    self._config,
                )
            return (
                "tool-call-delta",
                None,
                str(tool_id) if tool_id else None,
                str(tool_name) if tool_name else None,
                arguments_delta,
            )
        if usage is not None and not text_delta:
            return "usage", None, None, None, None
        text = redact_completion(text_delta, self._config) if text_delta else None
        return "text-delta", text, None, None, None

    @staticmethod
    def _publish_stream_frame(
        state: LlmSpanState,
        *,
        sequence: int,
        kind: str,
        text: str | None,
        tool_call_id: str | None,
        tool_name: str | None,
        arguments_delta: str | None,
    ) -> None:
        """Hand one frame to the stream-frame channel."""
        span_context = state.span.get_span_context()
        attributes = state.span.attributes or {}
        recorded_at = time.time_ns()
        publish_stream_frame(StreamFrameRecord(
            event_name=OJ_STREAM_FRAME_EVENT,
            timestamp_unix_nano=recorded_at,
            observed_timestamp_unix_nano=recorded_at,
            trace_id=f"{span_context.trace_id:032x}",
            span_id=f"{span_context.span_id:016x}",
            sequence=sequence,
            kind=kind,
            session_id=_attribute_text(attributes, GEN_AI_CONVERSATION_ID),
            execution_subject_id=_attribute_text(attributes, OJ_EXECUTION_SUBJECT_ID),
            execution_subject_session_id=_attribute_text(
                attributes,
                OJ_EXECUTION_SUBJECT_SESSION_ID,
            ),
            text=text,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            arguments_delta=arguments_delta,
            request_id=_attribute_text(attributes, OJ_REQUEST_ID),
            run_id=_attribute_text(attributes, OJ_RUN_ID),
            agent_mode=_attribute_text(attributes, OJ_AGENT_MODE),
        ))

    @staticmethod
    def _advance_stream_phase(
        state: LlmSpanState,
        *,
        sequence: int,
        kind: str,
        tool_call_id: str | None,
        tool_name: str | None,
    ) -> None:
        """Keep the span's phase markers in step with the frame stream."""
        if kind == "usage":
            # Usage carries no content and so belongs to no phase.
            return
        if not state.stream_opened:
            state.span.add_event(
                OJ_STREAM_OPEN_EVENT,
                attributes={OJ_EVENT_SEQUENCE: sequence},
            )
            state.stream_opened = True
        # A tool call is its own phase: consecutive calls share a kind but
        # describe different work, and a reader needs their boundary.
        phase = (kind, tool_call_id or "")
        if state.stream_phase == phase:
            state.stream_phase_last_sequence = sequence
            return
        OtelCallbackHandler._close_stream_phase(state)
        attributes: dict[str, Any] = {
            OJ_STREAM_KIND: kind,
            OJ_STREAM_PHASE_FIRST_SEQUENCE: sequence,
        }
        if tool_call_id:
            attributes[GEN_AI_TOOL_CALL_ID] = tool_call_id
        if tool_name:
            attributes[GEN_AI_TOOL_NAME] = tool_name
        state.span.add_event(OJ_STREAM_PHASE_OPEN_EVENT, attributes=attributes)
        state.stream_phase = phase
        state.stream_phase_last_sequence = sequence

    @staticmethod
    def _close_stream_phase(state: LlmSpanState) -> None:
        """Write the closing marker of the phase that just ended.

        A phase can only be closed once it is known to be over, which is when
        the next phase opens or the stream ends -- never on the frame that
        turns out to have been its last.
        """
        phase = state.stream_phase
        if phase is None:
            return
        attributes: dict[str, Any] = {
            OJ_STREAM_KIND: phase[0],
            OJ_STREAM_PHASE_LAST_SEQUENCE: state.stream_phase_last_sequence,
        }
        if phase[1]:
            attributes[GEN_AI_TOOL_CALL_ID] = phase[1]
        state.span.add_event(OJ_STREAM_PHASE_CLOSE_EVENT, attributes=attributes)
        state.stream_phase = None

    @staticmethod
    def _close_stream_markers(state: LlmSpanState) -> None:
        """Close the open phase and mark the end of the frame stream."""
        if not state.stream_opened:
            return
        OtelCallbackHandler._close_stream_phase(state)
        state.span.add_event(
            OJ_STREAM_CLOSE_EVENT,
            attributes={OJ_STREAM_FRAME_COUNT: state.stream_event_sequence},
        )

    @staticmethod
    def _message_occurrence_ids(messages: Any) -> tuple[str, ...]:
        normalized = OtelCallbackHandler._normalize_messages(messages)
        seen: dict[str, int] = {}
        occurrence_ids: list[str] = []
        system_slot = 0
        for message in normalized:
            metadata = _get_field(message, "metadata")
            explicit = metadata.get("context_message_id") if isinstance(metadata, Mapping) else None
            if not explicit:
                explicit = _get_field(message, "message_id") or _get_field(message, "id")
            if not explicit and isinstance(metadata, Mapping):
                explicit = metadata.get("message_id") or metadata.get("openjiuwen.message_id")
            if not explicit and _message_role(message) == "system":
                explicit = f"{REQUEST_SYSTEM_SLOT_PREFIX}{system_slot}"
                system_slot += 1
            if explicit:
                base = str(explicit)
                duplicate_index = seen.get(base, 0)
                seen[base] = duplicate_index + 1
                occurrence_ids.append(
                    base if duplicate_index == 0 else f"{base}#occurrence:{duplicate_index}"
                )
            else:
                occurrence_ids.append(uuid.uuid4().hex)
        return tuple(occurrence_ids)

    def _trajectory_value(self, value: Any, *, system_prompt: bool = False) -> Any:
        normalized = _json_compatible(value)
        if isinstance(normalized, str):
            protect = redact_system_prompt if system_prompt else redact_prompt
            return protect(normalized, self._config)
        if isinstance(normalized, list):
            return [
                self._trajectory_value(item, system_prompt=system_prompt)
                for item in normalized
            ]
        if isinstance(normalized, dict):
            return {
                key: self._trajectory_value(item, system_prompt=system_prompt)
                for key, item in normalized.items()
            }
        return normalized

    def _trajectory_messages(
        self,
        messages: Any,
        *,
        occurrence_ids: tuple[str, ...],
        source_metadata: tuple[Any, ...],
    ) -> list[dict[str, Any]]:
        normalized = self._normalize_messages(messages)
        ids = occurrence_ids
        if len(ids) != len(normalized):
            ids = self._message_occurrence_ids(normalized)
        result: list[dict[str, Any]] = []
        for index, message in enumerate(normalized):
            role = _message_role(message)
            is_system_prompt = (
                role == "system"
                and not self._is_prompt_attachment_history(message)
            )
            source_message_metadata = (
                source_metadata[index]
                if index < len(source_metadata)
                else None
            )
            item: dict[str, Any] = {
                "message_id": ids[index],
                "role": role,
                "content": self._trajectory_value(
                    _message_content(message),
                    system_prompt=is_system_prompt,
                ),
                **_trajectory_message_origin(message, source_message_metadata),
            }
            for key in ("tool_calls", "tool_call_id", "name"):
                value = _get_field(message, key)
                if value not in (None, ""):
                    item[key] = self._trajectory_value(value)
            metadata = _get_field(message, "metadata")
            if metadata is None:
                metadata = source_message_metadata
            if metadata is not None:
                # Saved Responses reply items go out as a summary: sealed reasoning stays in the session.
                item["metadata"] = self._trajectory_value(reply_items_summary(metadata))
            result.append(item)
        return result

    @staticmethod
    def _is_prompt_attachment_history(message: Any) -> bool:
        """Report whether this system message is injected dynamic context.

        Prompt-attachment snapshots and deltas are written into the
        conversation as it runs, so they belong to the chat history rather
        than to the instructions given alongside it.
        """

        metadata = _get_field(message, "metadata")
        return (
            isinstance(metadata, Mapping)
            and metadata.get("_openjiuwen_prompt_attachment_history") is True
        )

    def _record_standard_structured_input(self, span: Span, messages: Any) -> None:
        """Record the request as the two standard input attributes.

        ``gen_ai.system_instructions`` is defined as the instructions supplied
        separately from the chat history, which is the stable system prompt.
        A system turn injected into the conversation -- prompt-attachment
        history -- stays in ``gen_ai.input.messages`` as a ``system`` entry, so
        its boundary and its history marker survive; flattening it in with the
        instructions would lose both.

        Both attributes state a sequence reference when their value registers,
        keeping the restated conversation out of the span's in-memory
        footprint; see :func:`_set_sequence_addressed_attribute`.
        """

        normalized = self._normalize_messages(messages)
        system_parts: list[dict[str, Any]] = []
        input_messages: list[dict[str, Any]] = []
        for message in normalized:
            role = _message_role(message)
            structured = self._structured_message(message, is_output=False)
            if role == "system" and not self._is_prompt_attachment_history(message):
                system_parts.extend(
                    self._structured_content_parts(
                        _message_content(message),
                        redact_system_prompt,
                    )
                )
                continue
            input_messages.append(structured)
        if system_parts:
            _set_sequence_addressed_attribute(
                span,
                GEN_AI_SYSTEM_INSTRUCTIONS,
                # Compact separators: the registry rebuilds a stated value by
                # joining its per-element blobs, and only a compact dump makes
                # that rebuild reproduce the attached bytes exactly.
                json.dumps(system_parts, ensure_ascii=False, default=str, separators=(",", ":")),
            )
        if input_messages:
            _set_sequence_addressed_attribute(
                span,
                GEN_AI_INPUT_MESSAGES,
                json.dumps(input_messages, ensure_ascii=False, default=str, separators=(",", ":")),
            )

    def _record_input_message_provenance(self, span: Span, messages: Any) -> None:
        normalized = self._normalize_messages(messages)
        provenance_entries: list[dict[str, Any]] = []
        input_message_index = 0
        for request_message_index, message in enumerate(normalized):
            if _message_role(message) == "system":
                continue

            metadata = _get_field(message, "metadata")
            provenance = (
                metadata.get(OPENJIUWEN_MESSAGE_PROVENANCE_METADATA)
                if isinstance(metadata, Mapping)
                else None
            )
            if (
                isinstance(provenance, Mapping)
                and provenance.get("kind") == "prompt_attachment"
                and provenance.get("scope") == "request"
            ):
                items: list[dict[str, Any]] = []
                raw_items = provenance.get("items")
                if isinstance(raw_items, (list, tuple)):
                    for raw_item in raw_items:
                        if not isinstance(raw_item, Mapping):
                            continue
                        item: dict[str, Any] = {}
                        for key in ("id", "section", "kind", "source"):
                            value = raw_item.get(key)
                            if isinstance(value, str):
                                item[key] = value
                            elif key == "source" and value is None:
                                item[key] = None
                        priority = raw_item.get("priority")
                        if isinstance(priority, int) and not isinstance(priority, bool):
                            item["priority"] = priority
                        items.append(item)
                provenance_entries.append({
                    "request_message_index": request_message_index,
                    "input_message_index": input_message_index,
                    "kind": "prompt_attachment",
                    "scope": "request",
                    "items": items,
                })
            input_message_index += 1

        if provenance_entries:
            span.set_attribute(
                OJ_GEN_AI_INPUT_MESSAGE_PROVENANCE,
                json.dumps(provenance_entries, ensure_ascii=False),
            )

    def _record_structured_output(
        self,
        span: Span,
        response: Any,
        *,
        fallback_text: str = "",
    ) -> None:
        """Record the reply as the standard output attribute.

        Args:
            span: The LLM span to record on.
            response: The provider reply; may be a message object or bare text.
            fallback_text: Text to record when ``response`` carries no content
                of its own -- a plain string reply has no ``content`` field to
                read, and this attribute is the only carrier of the reply.
        """

        if response is None:
            return
        structured = self._structured_message(response, is_output=True)
        has_text = any(
            part.get("content") for part in structured.get("parts", [])
            if isinstance(part, Mapping)
        )
        if not has_text and fallback_text:
            structured.setdefault("parts", []).append({
                "type": "text",
                "content": redact_completion(fallback_text, self._config),
            })
        span.set_attribute(
            GEN_AI_OUTPUT_MESSAGES,
            json.dumps([structured], ensure_ascii=False, default=str),
        )

    @staticmethod
    def _normalize_messages(messages: Any) -> list[Any]:
        if messages is None:
            return []
        if isinstance(messages, str):
            return [{"role": "user", "content": messages}]
        if isinstance(messages, (list, tuple)):
            return list(messages)
        return [messages]

    def _structured_message(self, message: Any, *, is_output: bool) -> dict[str, Any]:
        role = _message_role(message) or ("assistant" if is_output else "user")
        redact = redact_completion if is_output else redact_prompt
        parts: list[dict[str, Any]] = []

        reasoning = _get_field(message, "reasoning_content")
        if reasoning not in (None, ""):
            parts.append({
                "type": "reasoning",
                "content": redact(_coerce_message_content(reasoning), self._config),
            })

        content = _message_content(message)
        raw_content = _coerce_message_content(content)
        if raw_content:
            if role == "tool":
                redacted_content = redact(raw_content, self._config)
                response_value = _json_value_if_unchanged(raw_content, redacted_content)
                part: dict[str, Any] = {
                    "type": "tool_call_response",
                    "response": response_value,
                }
                tool_call_id = _get_field(message, "tool_call_id")
                name = _get_field(message, "name")
                if tool_call_id:
                    part["id"] = str(tool_call_id)
                if name:
                    part["name"] = str(name)
                parts.append(part)
            else:
                parts.extend(self._structured_content_parts(content, redact))

        for tool_call in _get_field(message, "tool_calls") or []:
            # OpenAI-shape calls nest name/arguments under "function"; native
            # ones carry them directly. Read whichever this one uses.
            function = _get_field(tool_call, "function")
            raw_arguments = _coerce_message_content(
                _get_field(tool_call, "arguments")
                if _get_field(tool_call, "arguments") is not None
                else _get_field(function, "arguments")
            )
            redacted_arguments = redact(raw_arguments, self._config)
            part = {
                "type": "tool_call",
                "arguments": _json_value_if_unchanged(raw_arguments, redacted_arguments),
            }
            tool_id = _get_field(tool_call, "id")
            tool_name = _get_field(tool_call, "name") or _get_field(function, "name")
            if tool_id:
                part["id"] = str(tool_id)
            if tool_name:
                part["name"] = str(tool_name)
            parts.append(part)

        structured: dict[str, Any] = {"role": role, "parts": parts}
        if not is_output and role == "system":
            metadata = _get_field(message, "metadata")
            if (
                isinstance(metadata, Mapping)
                and metadata.get("_openjiuwen_prompt_attachment_history") is True
            ):
                history_mode = metadata.get("mode")
                if history_mode in {"snapshot", "delta"}:
                    structured["openjiuwen"] = {
                        "kind": "prompt_attachment_history",
                        "mode": history_mode,
                    }
        message_name = _get_field(message, "name")
        if message_name:
            structured["name"] = str(message_name)
        return structured

    def _structured_content_parts(
        self,
        content: Any,
        redact: Any,
    ) -> list[dict[str, Any]]:
        """Normalize ordered string/provider content without dropping payload.

        Provider multimodal parts do not share one schema. Their source type is
        retained verbatim. Known text-shaped parts expose a readable content
        string; every other dict is serialized into a redacted JSON content
        string so image/document-specific fields survive in the raw attribute
        and projector inspector even when the UI does not understand the type.
        """
        if content is None:
            return []
        items = list(content) if isinstance(content, (list, tuple)) else [content]
        parts: list[dict[str, Any]] = []
        for item in items:
            if isinstance(item, str):
                parts.append({
                    "type": "text",
                    "content": redact(item, self._config),
                })
                continue
            if not isinstance(item, dict):
                raw = _coerce_message_content(item)
                parts.append({
                    "type": "unknown",
                    "content": redact(raw, self._config),
                })
                continue

            part_type = str(item.get("type") or "unknown")
            text_value = item.get("text")
            if text_value is None:
                text_value = item.get("content")
            if (
                part_type in {"text", "input_text", "output_text"}
                and isinstance(text_value, str)
            ):
                part: dict[str, Any] = {
                    "type": part_type,
                    "content": redact(text_value, self._config),
                }
                extras = {
                    key: value
                    for key, value in item.items()
                    if key not in {"type", "text", "content"}
                }
                if extras:
                    raw_extras = json.dumps(extras, ensure_ascii=False, default=str)
                    protected_extras = redact(raw_extras, self._config)
                    part["metadata"] = _json_value_if_unchanged(
                        raw_extras,
                        protected_extras,
                    )
            else:
                payload = {key: value for key, value in item.items() if key != "type"}
                raw_payload = json.dumps(payload, ensure_ascii=False, default=str)
                part = {
                    "type": part_type,
                    "content": redact(raw_payload, self._config),
                }

            # Preserve profile-recognized scalar identity fields when present.
            # They are independently redacted because the JSON content above is
            # protected but these top-level mirrors would otherwise bypass it.
            for key in ("id", "name", "modality", "file_id", "uri"):
                value = item.get(key)
                if isinstance(value, str) and value:
                    part[key] = redact(value, self._config)
            parts.append(part)
        return parts

    def _record_response_details(self, state: LlmSpanState, response: Any) -> None:
        if response is None:
            return
        response_id = _get_field(response, "response_id")
        if response_id:
            state.span.set_attribute(GEN_AI_RESPONSE_ID, str(response_id))
        response_model = _get_field(response, "response_model")
        if response_model:
            state.span.set_attribute(GEN_AI_RESPONSE_MODEL, str(response_model))

        for field_name, attribute, redact in (
            ("prompt_token_ids", OJ_GEN_AI_RESPONSE_PROMPT_TOKEN_IDS, redact_prompt),
            ("completion_token_ids", OJ_GEN_AI_RESPONSE_COMPLETION_TOKEN_IDS, redact_completion),
            ("logprobs", OJ_GEN_AI_RESPONSE_LOGPROBS, redact_completion),
            ("parser_content", OJ_GEN_AI_RESPONSE_PARSER_RESULT, redact_completion),
        ):
            value = _get_field(response, field_name)
            if value is not None:
                raw = json.dumps(value, ensure_ascii=False, default=str)
                protected = redact(raw, self._config)
                state.span.set_attribute(
                    attribute,
                    raw if protected == raw else json.dumps(protected, ensure_ascii=False),
                )

        metadata = _get_field(response, "provider_metadata")
        if isinstance(metadata, dict):
            safe_metadata = {
                key: metadata[key]
                for key in _PROVIDER_METADATA_ALLOWLIST
                if key in metadata
            }
            if safe_metadata:
                state.span.set_attribute(
                    OJ_GEN_AI_RESPONSE_PROVIDER_METADATA,
                    json.dumps(safe_metadata, ensure_ascii=False, default=str),
                )
        provider_content = _get_field(response, "provider_content")
        if provider_content is not None:
            raw_provider_content = _coerce_message_content(provider_content)
            state.span.set_attribute(
                OJ_GEN_AI_RESPONSE_PROVIDER_CONTENT,
                redact_completion(raw_provider_content, self._config),
            )

    @staticmethod
    def _serialize_tool_inputs(inputs: Any) -> str:
        """Serialize the tool call's arguments for the tool span input.

        ``ToolCallEvents.TOOL_CALL_STARTED`` carries ``inputs=(args, kwargs)``
        — a 2-element tuple of positional and keyword arguments from the
        tool invocation. The model's tool call arguments are the single
        positional argument the runner passes; keyword arguments are
        framework-injected call context (session, callback context), not
        model output, so the attribute records the arguments alone. Session
        objects still render as ``"session:<id>"`` so they remain readable.
        Calls that do not fit that shape keep the whole invocation recorded.
        """
        if inputs is None:
            return ""

        def _sanitize(obj: Any) -> Any:
            if isinstance(obj, dict):
                return {k: _sanitize(v) for k, v in obj.items()}
            if isinstance(obj, (list, tuple)):
                return [_sanitize(v) for v in obj]
            if hasattr(obj, "get_session_id"):
                try:
                    return f"session:{obj.get_session_id()}"
                except Exception:
                    return "<Session>"
            return obj

        invocation = inputs if isinstance(inputs, tuple) and len(inputs) == 2 else None
        if invocation is not None:
            args, kwargs = invocation
            injected = isinstance(kwargs, dict) and all(
                key in _INJECTED_TOOL_KWARGS for key in kwargs
            )
            if injected and len(args) == 1:
                sanitized = _sanitize(args[0])
                try:
                    return json.dumps(sanitized, ensure_ascii=False, default=str)
                except (TypeError, ValueError):
                    return str(args[0])
            if injected and len(args) == 0:
                return "{}"

        try:
            sanitized = _sanitize(inputs)
            return json.dumps(sanitized, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            return str(inputs)

    @staticmethod
    def _serialize_tool_result(result: Any) -> str:
        if result is None:
            return ""
        if hasattr(result, "__str__") and not isinstance(result, dict):
            return str(result)
        try:
            return json.dumps(result, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            return str(result)

    @staticmethod
    def _next_request_number() -> int:
        """Allocate this request's number within the run it belongs to.

        The counter used to live on the root span, so a call made while no
        root span was resolvable got no number at all and the trajectory UI
        had to invent one. Key it by the root span when there is one and by
        the session otherwise, so every request is numbered either way.
        """

        root_span = get_root_span()
        with _REQUEST_SEQUENCE_LOCK:
            if root_span is not None:
                # Held on the span itself, so the counter dies with the run.
                request_number = int(
                    getattr(root_span, _REQUEST_SEQUENCE_ATTR, 0) or 0
                ) + 1
                setattr(root_span, _REQUEST_SEQUENCE_ATTR, request_number)
                return request_number
            key = str(get_current_session_id() or "unknown")
            request_number = _FALLBACK_REQUEST_SEQUENCES.get(key, 0) + 1
            _FALLBACK_REQUEST_SEQUENCES[key] = request_number
            _FALLBACK_REQUEST_SEQUENCES.move_to_end(key)
            while len(_FALLBACK_REQUEST_SEQUENCES) > _MAX_FALLBACK_REQUEST_SEQUENCES:
                _FALLBACK_REQUEST_SEQUENCES.popitem(last=False)
        return request_number

    @staticmethod
    def _next_model_request_dispatch_sequence(session_id: str) -> int:
        """Allocate an actual provider-dispatch sequence within one run."""
        root_span = get_root_span(session_id=session_id) if session_id else get_root_span()
        with _MODEL_REQUEST_SEQUENCE_LOCK:
            if root_span is not None:
                sequence = int(getattr(root_span, _MODEL_REQUEST_SEQUENCE_ATTR, 0) or 0) + 1
                setattr(root_span, _MODEL_REQUEST_SEQUENCE_ATTR, sequence)
                return sequence
            key = session_id or str(get_current_session_id() or "unknown")
            sequence = _FALLBACK_MODEL_REQUEST_SEQUENCES.get(key, 0) + 1
            _FALLBACK_MODEL_REQUEST_SEQUENCES[key] = sequence
            _FALLBACK_MODEL_REQUEST_SEQUENCES.move_to_end(key)
            while len(_FALLBACK_MODEL_REQUEST_SEQUENCES) > _MAX_FALLBACK_REQUEST_SEQUENCES:
                _FALLBACK_MODEL_REQUEST_SEQUENCES.popitem(last=False)
        return sequence

    @staticmethod
    def _matching_authoritative_tool_span(
        tool_name: str,
        tool_id: Any = None,
    ) -> Span | None:
        span = get_current_tool_span()
        if span is None or not span.is_recording():
            return None
        if not span.attributes.get(OJ_TOOL_AUTHORITATIVE):
            return None
        if str(span.attributes.get(GEN_AI_TOOL_NAME) or "") == tool_name:
            return span

        tool_protocol = str(span.attributes.get(OJ_TOOL_PROTOCOL) or "")
        if tool_protocol != "mcp" or tool_id is None:
            return None
        authoritative_id = str(
            span.attributes.get(OJ_TOOL_RESOURCE_ID)
            or ""
        )
        if not authoritative_id or authoritative_id != str(tool_id):
            return None
        return span

    @staticmethod
    def _derive_model_name(kwargs: dict[str, Any]) -> str:
        model_config = kwargs.get("model_config")
        if model_config is None:
            return ""
        return str(getattr(model_config, "model", "") or "")

    @staticmethod
    def _derive_provider_name(kwargs: dict[str, Any]) -> str:
        mcc = kwargs.get("model_client_config")
        if mcc is not None:
            cp = getattr(mcc, "client_provider", None)
            if cp:
                return str(cp.value if hasattr(cp, "value") else cp).lower()
        mc = kwargs.get("model_config")
        if mc is not None:
            cp = getattr(mc, "client_provider", None)
            if cp:
                return str(cp.value if hasattr(cp, "value") else cp).lower()
        return ""

    @staticmethod
    def _propagate_session_context(
        span: Span,
        *,
        include_additive: bool = True,
    ) -> None:
        """Propagate root/agent correlation attributes to a child span."""
        try:
            sources = (get_root_span(), get_current_agent_span())
            for source in sources:
                if source is None:
                    continue
                for key in (
                    GEN_AI_CONVERSATION_ID,
                    OJ_GATEWAY_REQUEST_ID,
                    OJ_REQUEST_ID,
                    OJ_RUN_ID,
                    ENDUSER_ID,
                    OJ_TURN_ID,
                    OJ_TURN_NUMBER,
                    OJ_GOAL_ID, OJ_GOAL_ATTEMPT_NUMBER,
                    OJ_EXECUTION_SUBJECT_ID,
                    OJ_EXECUTION_SUBJECT_DISPLAY_NAME,
                    OJ_EXECUTION_SUBJECT_KIND,
                    OJ_EXECUTION_SUBJECT_PARENT_ID,
                    OJ_EXECUTION_SUBJECT_SESSION_ID,
                    OJ_STEP_ID,
                    OJ_STEP_NUMBER,
                ):
                    value = source.attributes.get(key)
                    if value is not None:
                        span.set_attribute(key, value)
                if include_additive:
                    for key in (
                        GEN_AI_AGENT_DESCRIPTION,
                        GEN_AI_AGENT_ID,
                        GEN_AI_AGENT_NAME,
                        GEN_AI_AGENT_VERSION,
                    ):
                        value = source.attributes.get(key)
                        if value is not None:
                            span.set_attribute(key, value)
            # The root/agent session is the trajectory owner used by the sink
            # and HTTP path.  A nested subagent binds its isolated runtime
            # session while streaming, but that identity belongs in
            # OJ_EXECUTION_SUBJECT_SESSION_ID and must not move child records
            # into a different trajectory partition.
            owner_session_id = span.attributes.get(GEN_AI_CONVERSATION_ID)
            sid = str(owner_session_id or get_current_session_id() or "")
            if sid:
                span.set_attribute(GEN_AI_CONVERSATION_ID, sid)
        except Exception as exc:
            logger.warning("callback_handler: failed to propagate session context: {}", exc)

    @staticmethod
    def _copy_correlation_attributes(source: Span, target: Span) -> None:
        """Copy already-resolved correlation from one trajectory span."""
        for key in (
            GEN_AI_CONVERSATION_ID,
            GEN_AI_AGENT_DESCRIPTION,
            GEN_AI_AGENT_ID,
            GEN_AI_AGENT_NAME,
            GEN_AI_AGENT_VERSION,
            ENDUSER_ID,
            OJ_INFERENCE_ID,
            OJ_GATEWAY_REQUEST_ID,
            OJ_REQUEST_ID,
            OJ_RUN_ID,
            OJ_TURN_ID,
            OJ_TURN_NUMBER,
            OJ_EXECUTION_SUBJECT_ID,
            OJ_EXECUTION_SUBJECT_DISPLAY_NAME,
            OJ_EXECUTION_SUBJECT_KIND,
            OJ_EXECUTION_SUBJECT_PARENT_ID,
            OJ_EXECUTION_SUBJECT_REQUEST_NUMBER,
            OJ_EXECUTION_SUBJECT_SESSION_ID,
            OJ_STEP_ID,
            OJ_STEP_NUMBER,
            OJ_REQUEST_NUMBER,
            OJ_REQUEST_PURPOSE,
            OJ_GOAL_ID,
            OJ_GOAL_ATTEMPT_NUMBER,
            OJ_GOAL_ASSESSMENT_ID,
            OJ_GOAL_STRATEGY,
        ):
            value = source.attributes.get(key)
            if value is not None:
                target.set_attribute(key, value)

    @staticmethod
    def _stamp_parent_member_name(span: Span) -> None:
        """Stamp ``agentteam.member.name`` from the current agent span.

        The current agent iteration/invoke span carries ``AT_MEMBER_NAME``
        (contributed by ``TeamObservabilityRail`` when the agent runs in a
        team; absent otherwise).  Child
        llm.call / reasoning / tool spans do not, so this copies the member
        name down so every child span stays attributable.

        The call sites are inside callback handlers that normally fire during
        an agent iteration, but pre-iteration LLM calls (e.g. image probe
        during ``_ensure_initialized``) legitimately have no agent span.
        """
        try:
            agent_span = get_current_agent_span()
            if agent_span is None:
                logger.debug(
                    "callback_handler: _stamp_parent_member_name — "
                    "no agent span in context; span={} will not carry agentteam.member.name",
                    span.name,
                )
                return
            raw = agent_span.attributes.get(AT_MEMBER_NAME)
            if raw is not None:
                span.set_attribute(AT_MEMBER_NAME, str(raw))
        except Exception as exc:
            logger.warning("callback_handler: failed to stamp member name: {}", exc)
