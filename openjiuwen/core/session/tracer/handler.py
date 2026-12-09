# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

import copy
import json
from abc import ABC, abstractmethod
from datetime import datetime
from enum import Enum
from typing import Any

from dateutil.tz import tzlocal

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.common.logging import session_logger, LogEventType
from openjiuwen.core.session.stream.manager import StreamWriterManager
from openjiuwen.core.session.tracer.data import InvokeType, NodeStatus
from openjiuwen.core.session.tracer.span import Span, TraceAgentSpan, TraceWorkflowSpan
from openjiuwen.core.session.tracer.span import SpanManager
from openjiuwen.core.graph.pregel import GraphInterrupt

# Bound tracer_agent wire payloads so a single span (e.g. Grep on a huge
# single-line HTML file) cannot exceed downstream WebSocket send budgets
# (~6 MiB). Limits apply only to the emitted stream payload, not the live span.
_TRACER_AGENT_IO_MAX_BYTES = 512 * 1024
_TRACER_AGENT_STRING_MAX_BYTES = 128 * 1024
_TRACER_AGENT_TRUNCATE_SUFFIX = "...[truncated]"


def _utf8_json_size(value: Any) -> int:
    try:
        return len(json.dumps(value, ensure_ascii=False, default=str).encode("utf-8"))
    except (TypeError, ValueError, OverflowError):
        return len(str(value).encode("utf-8"))


def _truncate_utf8(text: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    suffix = _TRACER_AGENT_TRUNCATE_SUFFIX
    suffix_bytes = suffix.encode("utf-8")
    if len(suffix_bytes) >= max_bytes:
        # Budget smaller than marker: emit a pure UTF-8-safe prefix, no suffix.
        return encoded[:max_bytes].decode("utf-8", errors="ignore")
    keep = max_bytes - len(suffix_bytes)
    return encoded[:keep].decode("utf-8", errors="ignore") + suffix


def _truncate_string_leaves(value: Any, max_string_bytes: int) -> Any:
    if isinstance(value, str):
        return _truncate_utf8(value, max_string_bytes)
    if isinstance(value, dict):
        return {key: _truncate_string_leaves(item, max_string_bytes) for key, item in value.items()}
    if isinstance(value, list):
        return [_truncate_string_leaves(item, max_string_bytes) for item in value]
    if isinstance(value, tuple):
        return tuple(_truncate_string_leaves(item, max_string_bytes) for item in value)
    return value


def _build_budget_stub(original_bytes: int, max_bytes: int, *, dropped: int | None = None) -> dict[str, Any]:
    """Build a truncation stub whose JSON encoding is guaranteed <= max_bytes."""
    stub: dict[str, Any] = {
        "_truncated": True,
        "original_bytes": int(original_bytes),
        "preview": "",
    }
    if dropped is not None:
        stub["dropped"] = int(dropped)

    if max_bytes <= 0:
        # Absolute floor: drop optional fields until tiny.
        return {"_truncated": True, "original_bytes": int(original_bytes)}

    if _utf8_json_size(stub) > max_bytes:
        return {"_truncated": True, "original_bytes": int(original_bytes)}

    # Grow preview with binary search; re-check JSON size so escapes cannot blow budget.
    lo, hi = 0, max_bytes
    best_preview = ""
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = "x" * mid
        stub["preview"] = candidate
        if _utf8_json_size(stub) <= max_bytes:
            best_preview = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    stub["preview"] = best_preview
    return stub


def _fit_list_under_budget(
    items: list[Any],
    max_bytes: int,
    original_bytes: int,
) -> list[Any]:
    """Keep a type-stable list: prefix items + trailing truncation marker."""
    if max_bytes <= 0:
        return [_build_budget_stub(original_bytes, 0, dropped=len(items))]

    kept: list[Any] = []
    for item in items:
        # Reserve a marker slot while scanning so the final frame stays in budget.
        trial = kept + [item, {
            "_truncated": True,
            "original_bytes": original_bytes,
            "dropped": len(items) - len(kept) - 1,
        }]
        if _utf8_json_size(trial) <= max_bytes:
            kept.append(item)
            continue
        break

    dropped = len(items) - len(kept)
    if dropped <= 0 and _utf8_json_size(kept) <= max_bytes:
        return kept

    result = kept + [{
        "_truncated": True,
        "original_bytes": original_bytes,
        "dropped": max(dropped, 0),
    }]
    while result and _utf8_json_size(result) > max_bytes:
        if len(result) > 1:
            result.pop(-2)
            result[-1] = {
                "_truncated": True,
                "original_bytes": original_bytes,
                "dropped": len(items) - (len(result) - 1),
            }
        else:
            return [_build_budget_stub(original_bytes, max_bytes, dropped=len(items))]
    return result


def bound_tracer_agent_io(
    value: Any,
    *,
    max_bytes: int = _TRACER_AGENT_IO_MAX_BYTES,
    max_string_bytes: int = _TRACER_AGENT_STRING_MAX_BYTES,
) -> Any:
    """Return a size-bounded copy of tracer inputs/outputs for wire emission.

    Prefer truncating oversized string leaves so nested structures used by UI
    restore (e.g. ``outputs.outputs.data``) stay intact. Fall back to
    type-preserving shrink (list prefix / dict stub) when still too large.
    The returned value's JSON encoding is guaranteed ``<= max_bytes`` (when
    ``max_bytes > 0``).
    """
    if value is None:
        return None

    original_bytes = _utf8_json_size(value)
    if max_bytes <= 0:
        if isinstance(value, list):
            return [_build_budget_stub(original_bytes, 0, dropped=len(value))]
        if isinstance(value, tuple):
            return (_build_budget_stub(original_bytes, 0, dropped=len(value)),)
        return _build_budget_stub(original_bytes, 0)

    string_cap = min(max_string_bytes, max_bytes)
    bounded = _truncate_string_leaves(value, string_cap)
    size = _utf8_json_size(bounded)
    if size <= max_bytes:
        return bounded

    # Still too large: progressively shrink string leaves.
    for string_limit in (string_cap // 2, string_cap // 4, 4096, 1024, 256, 64):
        if string_limit <= 0:
            continue
        candidate = _truncate_string_leaves(value, string_limit)
        if _utf8_json_size(candidate) <= max_bytes:
            return candidate

    if isinstance(value, str):
        return _truncate_utf8(value, max_bytes)

    if isinstance(value, list):
        source = bounded if isinstance(bounded, list) else value
        return _fit_list_under_budget(source, max_bytes, original_bytes)

    if isinstance(value, tuple):
        source = list(bounded) if isinstance(bounded, tuple) else list(value)
        return tuple(_fit_list_under_budget(source, max_bytes, original_bytes))

    # dict / other: budget-safe stub (JSON size re-checked after escapes).
    return _build_budget_stub(original_bytes, max_bytes)


class TracerHandlerName(Enum):
    """
    Trigger handler name.
    """
    TRACE_AGENT = "tracer_agent"
    TRACER_WORKFLOW = "tracer_workflow"


class TraceExtAgentHandler(ABC):
    """Base class for externally registered agent handlers.

    Defines all event methods that agent handlers must implement.
    Unlike TraceBaseHandler, this class does not require StreamWriterManager
    or tracer's SpanManager. External handlers can freely choose their own
    span management approach (e.g., OpenTelemetry Tracer).
    """

    def __init__(self):
        self._trace_id: str = ""
        self._session_id: str | None = None

    def set_trace_id(self, trace_id: str) -> None:
        """Inject the tracer UUID into this handler.

        Called by ``Tracer.init()`` to associate extension handlers with
        the current tracer session. Subclasses can use ``self._trace_id``
        to bridge OTel traces with tracer's UUID.
        """
        self._trace_id = trace_id

    def set_session_id(self, session_id: str | None) -> None:
        """Inject the session identifier associated with the current tracer."""
        self._session_id = session_id

    # --- LLM events ---
    @abstractmethod
    async def on_llm_start(self, span: TraceAgentSpan, inputs: Any, instance_info: dict, **kwargs):
        ...

    @abstractmethod
    async def on_llm_request(self, span: TraceAgentSpan, **kwargs):
        ...

    @abstractmethod
    async def on_llm_end(self, span: TraceAgentSpan, outputs, **kwargs):
        ...

    @abstractmethod
    async def on_llm_error(self, span: TraceAgentSpan, error, **kwargs):
        ...

    # --- Plugin (Tool) events ---
    @abstractmethod
    async def on_plugin_start(self, span: TraceAgentSpan, inputs: Any, instance_info: dict, **kwargs):
        ...

    @abstractmethod
    async def on_plugin_end(self, span: TraceAgentSpan, outputs, **kwargs):
        ...

    @abstractmethod
    async def on_plugin_error(self, span: TraceAgentSpan, error, **kwargs):
        ...

    # --- Prompt events ---
    @abstractmethod
    async def on_prompt_start(self, span: TraceAgentSpan, inputs: Any, instance_info: dict, **kwargs):
        ...

    @abstractmethod
    async def on_prompt_end(self, span: TraceAgentSpan, outputs, **kwargs):
        ...

    @abstractmethod
    async def on_prompt_error(self, span: TraceAgentSpan, error, **kwargs):
        ...

    # --- Chain events ---
    @abstractmethod
    async def on_chain_start(self, span: TraceAgentSpan, inputs: Any, instance_info: dict, **kwargs):
        ...

    @abstractmethod
    async def on_chain_end(self, span: TraceAgentSpan, outputs, **kwargs):
        ...

    @abstractmethod
    async def on_chain_error(self, span: TraceAgentSpan, error, **kwargs):
        ...

    # --- Retriever events ---
    @abstractmethod
    async def on_retriever_start(self, span: TraceAgentSpan, inputs: Any, instance_info: dict, **kwargs):
        ...

    @abstractmethod
    async def on_retriever_end(self, span: TraceAgentSpan, outputs, **kwargs):
        ...

    @abstractmethod
    async def on_retriever_error(self, span: TraceAgentSpan, error, **kwargs):
        ...

    # --- Evaluator events ---
    @abstractmethod
    async def on_evaluator_start(self, span: TraceAgentSpan, inputs: Any, instance_info: dict, **kwargs):
        ...

    @abstractmethod
    async def on_evaluator_end(self, span: TraceAgentSpan, outputs, **kwargs):
        ...

    @abstractmethod
    async def on_evaluator_error(self, span: TraceAgentSpan, error, **kwargs):
        ...

    # --- Workflow events (agent-level workflow invocation) ---
    @abstractmethod
    async def on_workflow_start(self, span: TraceAgentSpan, inputs: Any, instance_info: dict, **kwargs):
        ...

    @abstractmethod
    async def on_workflow_end(self, span: TraceAgentSpan, outputs, **kwargs):
        ...

    @abstractmethod
    async def on_workflow_error(self, span: TraceAgentSpan, error, **kwargs):
        ...


class TraceExtWorkflowHandler(ABC):
    """Base class for externally registered workflow handlers.

    Defines all event methods that workflow handlers must implement.
    Unlike TraceBaseHandler, this class does not require StreamWriterManager
    or tracer's SpanManager. External handlers can freely choose their own
    span management approach (e.g., OpenTelemetry Tracer).
    """

    def __init__(self):
        self._trace_id: str = ""
        self._session_id: str | None = None

    def set_trace_id(self, trace_id: str) -> None:
        """Inject the tracer UUID into this handler.

        Called by ``Tracer.init()`` to associate extension handlers with
        the current tracer session. Subclasses can use ``self._trace_id``
        to bridge OTel traces with tracer's UUID.
        """
        self._trace_id = trace_id

    def set_session_id(self, session_id: str | None) -> None:
        """Inject the session identifier associated with the current tracer."""
        self._session_id = session_id

    # --- Lifecycle events ---
    @abstractmethod
    async def on_call_start(self, invoke_id: str, metadata: dict = None, inputs: Any = None,
                            need_send: bool = False, source_ids: list = None, **kwargs):
        ...

    @abstractmethod
    async def on_call_done(self, invoke_id: str, outputs: Any = None, **kwargs):
        ...

    async def on_call_cancel(self, invoke_id: str, workflow_id: str, session_id: str | None = None, **kwargs):
        """Optionally handle cancellation of a workflow component."""

    # --- Input/output events ---
    @abstractmethod
    async def on_pre_invoke(self, invoke_id: str, inputs: Any, component_metadata: dict,
                            need_send: bool = False, **kwargs):
        ...

    @abstractmethod
    async def on_pre_stream(self, invoke_id: str, chunk, need_send: bool = False, **kwargs):
        ...

    @abstractmethod
    async def on_invoke(self, invoke_id: str, on_invoke_data: dict = None,
                        exception: Exception = None, **kwargs):
        ...

    @abstractmethod
    async def on_post_invoke(self, invoke_id: str, outputs, inputs=None, **kwargs):
        ...

    @abstractmethod
    async def on_post_stream(self, invoke_id: str, chunk, **kwargs):
        ...

    # --- Interactive events ---
    @abstractmethod
    async def on_interact(self, invoke_id: str, inputs: Any, component_metadata: dict,
                          need_send: bool = False, **kwargs):
        ...


class TraceBaseHandler:
    def __init__(self, stream_writer_manager: StreamWriterManager, span_manager: SpanManager):
        self._stream_writer = stream_writer_manager.get_trace_writer()
        self._span_manager = span_manager

    async def emit_stream_writer(self, data):
        await self._emit_stream_writer(data)

    @abstractmethod
    def _format_data(self, span: Span) -> dict:
        ...

    async def _emit_stream_writer(self, span):
        if self._stream_writer is None:
            return
        await self._stream_writer.write(self._format_data(span))

    async def _send_data(self, span, exclude=None):
        if exclude:
            clean_dict = span.model_dump(exclude=exclude)
            await self.emit_stream_writer(type(span).model_validate(clean_dict))
            return
        await self.emit_stream_writer(copy.deepcopy(span))

    @staticmethod
    def _get_elapsed_time(start_time: datetime, end_time: datetime) -> str:
        """get elapsed time"""
        elapsed_time = end_time - start_time
        ms = elapsed_time.total_seconds() * 1000
        if ms < 1000:
            return f"{ms:.0f}ms"
        return f"{(ms / 1000):.2f}s"

    @staticmethod
    def _get_node_status(span: Span) -> str:
        if span.error:
            return NodeStatus.ERROR.value
        inner_error = getattr(span, "inner_error", None)
        if inner_error:
            return NodeStatus.ERROR.value
        if span.on_invoke_data:
            return NodeStatus.RUNNING.value if not span.end_time else NodeStatus.FINISH.value
        if span.end_time:
            return NodeStatus.FINISH.value
        return NodeStatus.START.value


class TraceAgentHandler(TraceBaseHandler):
    def __init__(self, stream_writer_manager, span_manager):
        super().__init__(stream_writer_manager, span_manager)

    def event_name(self):
        return TracerHandlerName.TRACE_AGENT.value

    def _format_data(self, span: TraceAgentSpan) -> dict:
        if span.status != NodeStatus.INTERRUPTED.value:
            span.status = self._get_node_status(span)
        payload = span.model_dump(by_alias=True)
        if "inputs" in payload:
            payload["inputs"] = bound_tracer_agent_io(payload.get("inputs"))
        if "outputs" in payload:
            payload["outputs"] = bound_tracer_agent_io(payload.get("outputs"))
        if "onInvokeData" in payload and payload.get("onInvokeData") is not None:
            payload["onInvokeData"] = bound_tracer_agent_io(payload.get("onInvokeData"))
        return {"type": self.event_name(), "payload": payload}

    def _get_tracer_agent_span(self, invoke_id: str) -> TraceAgentSpan:
        span = self._span_manager.get_span(invoke_id)
        if span is not None:
            return span
        return self._span_manager.create_agent_span(self._span_manager.last_span)

    def _update_start_trace_data(self, span: TraceAgentSpan, invoke_type: str, inputs: Any, instance_info: dict,
                                 **kwargs):
        try:
            meta_data = json.loads(
                json.dumps(instance_info, ensure_ascii=False,
                           default=lambda _obj: f"<<no-serializable: {type(_obj).__qualname__}>>")
            )
        except json.decoder.JSONDecodeError as err:
            session_logger.error(
                "Failed to process metadata for trace",
                event_type=LogEventType.SYSTEM_ERROR,
                metadata={"error": str(err), "instance_info": str(instance_info)}
            )
            raise ValueError(f"meta_data error: Decoder error") from err

        update_data = {
            "start_time": datetime.now(tz=tzlocal()).replace(tzinfo=None),
            "invoke_type": invoke_type,
            "inputs": inputs,
            "instance_info": instance_info,
            "name": instance_info["class_name"],
            "meta_data": meta_data
        }
        self._span_manager.update_span(span, update_data)

    def _update_end_trace_data(self, span: TraceAgentSpan, outputs, **kwargs):
        end_time = datetime.now(tz=tzlocal()).replace(tzinfo=None)
        elapsed_time = self._get_elapsed_time(span.start_time, end_time) if span.start_time else None
        update_data = {
            "end_time": end_time,
            "outputs": outputs
        }
        if elapsed_time is not None:
            update_data["elapsed_time"] = elapsed_time
        self._span_manager.update_span(span, update_data)

    def _update_error_trace_data(self, span: TraceAgentSpan, error, **kwargs):
        end_time = datetime.now(tz=tzlocal()).replace(tzinfo=None)
        if isinstance(error, BaseError):
            error_info = {"error_code": error.status.code, "message": error.message}
        else:
            error_info = {"error_code": StatusCode.WORKFLOW_EXECUTION_ERROR.code,
                          "message": StatusCode.WORKFLOW_EXECUTION_ERROR.errmsg.format(reason=str(error), workflow="")}
        elapsed_time = self._get_elapsed_time(span.start_time, end_time) if span.start_time else None
        update_data = {
            "end_time": end_time,
            "error": error_info
        }
        if elapsed_time is not None:
            update_data["elapsed_time"] = elapsed_time
        self._span_manager.update_span(span, update_data)

    def _update_running_trace_data(self, span: TraceAgentSpan, **kwargs):
        if not isinstance(span.on_invoke_data, list):
            span.on_invoke_data = []
        span.on_invoke_data.append(kwargs)

        self._span_manager.update_span(span, {})

    async def on_chain_start(self, span: TraceAgentSpan, inputs: Any, instance_info: dict, **kwargs):
        self._update_start_trace_data(invoke_type=InvokeType.CHAIN.value, span=span, inputs=inputs,
                                      instance_info=instance_info, **kwargs)
        await self._send_data(span)

    async def on_chain_end(self, span: TraceAgentSpan, outputs, **kwargs):
        self._update_end_trace_data(span=span, outputs=outputs, **kwargs)
        await self._send_data(span)

    async def on_chain_error(self, span: TraceAgentSpan, error, **kwargs):
        self._update_error_trace_data(span=span, error=error, **kwargs)
        await self._send_data(span)

    async def on_llm_start(self, span: TraceAgentSpan, inputs: Any, instance_info: dict, **kwargs):
        self._update_start_trace_data(invoke_type=InvokeType.LLM.value, span=span, inputs=inputs,
                                      instance_info=instance_info, **kwargs)
        await self._send_data(span)

    async def on_llm_request(self, span: TraceAgentSpan, **kwargs):
        self._update_running_trace_data(span=span, **kwargs)
        await self._send_data(span)

    async def on_llm_end(self, span: TraceAgentSpan, outputs, **kwargs):
        self._update_end_trace_data(span=span, outputs=outputs, **kwargs)
        await self._send_data(span)

    async def on_llm_error(self, span: TraceAgentSpan, error, **kwargs):
        self._update_error_trace_data(span=span, error=error, **kwargs)
        await self._send_data(span)

    async def on_prompt_start(self, span: TraceAgentSpan, inputs: Any, instance_info: dict, **kwargs):
        self._update_start_trace_data(invoke_type=InvokeType.PROMPT.value, span=span, inputs=inputs,
                                      instance_info=instance_info, **kwargs)
        await self._send_data(span)

    async def on_prompt_end(self, span: TraceAgentSpan, outputs, **kwargs):
        self._update_end_trace_data(span=span, outputs=outputs, **kwargs)
        await self._send_data(span)

    async def on_prompt_error(self, span: TraceAgentSpan, error, **kwargs):
        self._update_error_trace_data(span=span, error=error, **kwargs)
        await self._send_data(span)

    async def on_plugin_start(self, span: TraceAgentSpan, inputs: Any, instance_info: dict, **kwargs):
        self._update_start_trace_data(invoke_type=InvokeType.PLUGIN.value, span=span, inputs=inputs,
                                      instance_info=instance_info, **kwargs)
        await self._send_data(span)

    async def on_plugin_end(self, span: TraceAgentSpan, outputs, **kwargs):
        self._update_end_trace_data(span=span, outputs=outputs, **kwargs)
        await self._send_data(span)

    async def on_plugin_error(self, span: TraceAgentSpan, error, **kwargs):
        self._update_error_trace_data(span=span, error=error, **kwargs)
        await self._send_data(span)

    async def on_retriever_start(self, span: TraceAgentSpan, inputs: Any, instance_info: dict, **kwargs):
        self._update_start_trace_data(invoke_type=InvokeType.RETRIEVER.value, span=span, inputs=inputs,
                                      instance_info=instance_info, **kwargs)
        await self._send_data(span)

    async def on_retriever_end(self, span: TraceAgentSpan, outputs, **kwargs):
        self._update_end_trace_data(span=span, outputs=outputs, **kwargs)
        await self._send_data(span)

    async def on_retriever_error(self, span: TraceAgentSpan, error, **kwargs):
        self._update_error_trace_data(span=span, error=error, **kwargs)
        await self._send_data(span)

    async def on_evaluator_start(self, span: TraceAgentSpan, inputs: Any, instance_info: dict, **kwargs):
        self._update_start_trace_data(invoke_type=InvokeType.EVALUATOR.value, span=span, inputs=inputs,
                                      instance_info=instance_info, **kwargs)
        await self._send_data(span)

    async def on_evaluator_end(self, span: TraceAgentSpan, outputs, **kwargs):
        self._update_end_trace_data(span=span, outputs=outputs, **kwargs)
        await self._send_data(span)

    async def on_evaluator_error(self, span: TraceAgentSpan, error, **kwargs):
        self._update_error_trace_data(span=span, error=error, **kwargs)
        await self._send_data(span)

    async def on_workflow_start(self, span: TraceAgentSpan, inputs: Any, instance_info: dict, **kwargs):
        self._update_start_trace_data(invoke_type=InvokeType.WORKFLOW.value, span=span, inputs=inputs,
                                      instance_info=instance_info, **kwargs)
        await self._send_data(span)

    async def on_workflow_end(self, span: TraceAgentSpan, outputs, **kwargs):
        self._update_end_trace_data(span=span, outputs=outputs, **kwargs)
        await self._send_data(span)

    async def on_workflow_error(self, span: TraceAgentSpan, error, **kwargs):
        self._update_error_trace_data(span=span, error=error, **kwargs)
        await self._send_data(span)


class TraceWorkflowHandler(TraceBaseHandler):
    def __init__(self, stream_writer_manager, span_manager):
        super().__init__(stream_writer_manager, span_manager)

    def event_name(self) -> str:
        return TracerHandlerName.TRACER_WORKFLOW.value

    def _format_data(self, span: TraceWorkflowSpan) -> dict:
        if span.status != NodeStatus.INTERRUPTED.value:
            span.status = self._get_node_status(span)
        result = span.model_dump(exclude_none=True, by_alias=True, exclude={"child_invokes_id", "llm_invoke_data"})
        return {"type": self.event_name(),
                "payload": result}

    def _get_tracer_workflow_span(self, invoke_id: str) -> TraceWorkflowSpan:
        span = self._span_manager.get_span(invoke_id)
        if span is not None:
            return span
        return self._span_manager.create_workflow_span(invoke_id, self._span_manager.last_span)

    async def on_call_start(self, invoke_id: str, metadata: dict = None, inputs: Any = None,
                            need_send: bool = False, source_ids: list = None,
                            **kwargs):
        span = self._get_tracer_workflow_span(invoke_id)
        update_data = {
            "start_time": datetime.now(tz=tzlocal()).replace(tzinfo=None),
            "invoke_type": type,
            "on_invoke_data": [],
            "inputs": inputs,
            "outputs": None,
            "stream_outputs": [],
            "source_ids": source_ids,
            **metadata
        }
        self._span_manager.update_span(span, update_data)
        if need_send:
            await self._send_data(span)

    async def on_pre_invoke(self, invoke_id: str, inputs: Any, component_metadata: dict, need_send: bool = False,
                            **kwargs):
        span = self._get_tracer_workflow_span(invoke_id)

        update_data = {
            "inputs": inputs,
            **component_metadata
        }
        self._span_manager.update_span(span, update_data)
        if need_send:
            await self._send_data(span, exclude={"outputs", "stream_outputs"})

    async def on_pre_stream(self, invoke_id: str, chunk, need_send: bool = False, **kwargs):
        span = self._get_tracer_workflow_span(invoke_id)
        if chunk and isinstance(chunk, dict):
            span.append_stream_inputs(chunk)
        if need_send:
            await self._send_data(span, exclude={"outputs", "stream_outputs"})

    async def on_invoke(self, invoke_id: str, on_invoke_data: dict = None, exception: Exception = None, **kwargs):
        span = self._get_tracer_workflow_span(invoke_id)
        update_data = {}
        end_time = datetime.now(tz=tzlocal()).replace(tzinfo=None)
        if exception is not None:
            if isinstance(exception, BaseError):
                span.error = {"error_code": exception.code, "message": exception.message}
            elif isinstance(exception, GraphInterrupt):
                span.status = NodeStatus.INTERRUPTED.value
            else:
                span.error = {"error_code": StatusCode.WORKFLOW_EXECUTION_ERROR.code,
                              "message": StatusCode.WORKFLOW_EXECUTION_ERROR.errmsg.format(reason=str(exception))}
            if on_invoke_data:
                if isinstance(on_invoke_data, dict) and "inner_error" in on_invoke_data:
                    span.inner_error = on_invoke_data["inner_error"]
                    span.on_invoke_data.append(on_invoke_data)
                else:
                    span.on_invoke_data.append(on_invoke_data)
            update_data = {
                "end_time": end_time
            }
            elapsed_time = self._get_elapsed_time(span.start_time, end_time) if span.start_time else None
            if elapsed_time is not None:
                update_data["elapsed_time"] = elapsed_time
        else:
            if not isinstance(span.on_invoke_data, list):
                span.on_invoke_data = []
            if isinstance(on_invoke_data, dict) and "inner_error" in on_invoke_data:
                span.inner_error = on_invoke_data["inner_error"]
                span.on_invoke_data.append(on_invoke_data)
            else:
                span.on_invoke_data.append(on_invoke_data)
        self._span_manager.update_span(span, update_data)

        await self._send_data(span)
        # Retry intermediate error: history stays in on_invoke_data; clear span field
        # so the next pre_invoke trace is not emitted as error again.
        if (
            exception is None
            and isinstance(on_invoke_data, dict)
            and "inner_error" in on_invoke_data
        ):
            span.inner_error = None
            self._span_manager.update_span(span, {"inner_error": None})
        if exception and span.component_type == "LLM":
            self._span_manager.update_span(span, {})

    async def on_post_stream(self, invoke_id: str, chunk, **kwargs):
        span = self._get_tracer_workflow_span(invoke_id)
        span.append_stream_output(chunk)

    async def on_post_invoke(self, invoke_id: str, outputs, inputs=None, **kwargs):
        span = self._get_tracer_workflow_span(invoke_id)
        update_data = {
            "outputs": outputs,
        }
        if inputs and span.component_type in ["End", "Message"]:
            span.inputs = inputs
        self._span_manager.update_span(span, update_data)

    async def on_call_done(self, invoke_id, outputs: Any = None, **kwargs):
        span = self._get_tracer_workflow_span(invoke_id)
        end_time = datetime.now(tz=tzlocal()).replace(tzinfo=None)
        elapsed_time = self._get_elapsed_time(span.start_time, end_time) if span.start_time else None
        update_data = {"end_time": end_time, "outputs": outputs} if outputs is not None else {"end_time": end_time}
        if elapsed_time is not None:
            update_data["elapsed_time"] = elapsed_time
        self._span_manager.update_span(span, update_data)
        await self._send_data(span)
        if span.component_type == "End" and span.end_time:
            self._span_manager.update_span(span, {})

    async def on_interact(self, invoke_id: str, inputs: Any, component_metadata: dict, need_send: bool = False,
                          **kwargs):
        span = self._get_tracer_workflow_span(invoke_id)

        update_data = {
            "interactive_inputs": inputs,
            **component_metadata
        }
        self._span_manager.update_span(span, update_data)
        if need_send:
            await self._send_data(span, exclude={"outputs", "stream_outputs"})
