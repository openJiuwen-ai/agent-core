# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for tracer_otel handlers (OtelAgentHandler, OtelWorkflowHandler).

Uses InMemorySpanExporter to verify span creation, attributes, parent-child
relationships, and error marking.
"""

import json
from datetime import datetime, timedelta

import pytest
from opentelemetry import context as otel_context
from opentelemetry import trace

from openjiuwen.core.common.exception.codes import StatusCode as OJStatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.foundation.llm.schema.message import (
    AssistantMessage,
    SystemMessage,
    UsageMetadata,
    UserMessage,
)
from openjiuwen.core.graph.pregel import GraphInterrupt, Interrupt
from openjiuwen.core.session.tracer.data import InvokeType, NodeStatus
from openjiuwen.core.session.tracer.handler import TracerHandlerName
from openjiuwen.core.session.tracer.span import SpanManager
from openjiuwen.core.session.tracer.tracer import Tracer, TracerHandlerRegistry
from openjiuwen.extensions.tracer_otel.config import OtelTracerConfig
from openjiuwen.extensions.tracer_otel.handler import OtelAgentHandler, OtelWorkflowHandler
from openjiuwen.extensions.tracer_otel.semconv import (
    ERROR_TYPE,
    GEN_AI_AGENT_DESCRIPTION,
    GEN_AI_AGENT_ID,
    GEN_AI_AGENT_NAME,
    GEN_AI_CONVERSATION_ID,
    GEN_AI_DATA_SOURCE_ID,
    GEN_AI_EMBEDDINGS_DIMENSION_COUNT,
    GEN_AI_INPUT_MESSAGES,
    GEN_AI_MEMORY_RECORD_COUNT,
    GEN_AI_OPERATION_NAME,
    GEN_AI_OUTPUT_MESSAGES,
    GEN_AI_PROVIDER_NAME,
    GEN_AI_REQUEST_MAX_TOKENS,
    GEN_AI_REQUEST_MODEL,
    GEN_AI_REQUEST_REASONING_LEVEL,
    GEN_AI_REQUEST_STOP_SEQUENCES,
    GEN_AI_REQUEST_TEMPERATURE,
    GEN_AI_REQUEST_TOP_K,
    GEN_AI_REQUEST_TOP_P,
    GEN_AI_RESPONSE_FINISH_REASONS,
    GEN_AI_RESPONSE_MODEL,
    GEN_AI_RESPONSE_TIME_TO_FIRST_CHUNK,
    GEN_AI_RETRIEVAL_DOCUMENTS,
    GEN_AI_RETRIEVAL_QUERY_TEXT,
    GEN_AI_RETRIEVAL_TOP_K,
    GEN_AI_SYSTEM_INSTRUCTIONS,
    GEN_AI_TOOL_CALL_ID,
    GEN_AI_TOOL_NAME,
    GEN_AI_TOOL_TYPE,
    GEN_AI_USAGE_CACHE_READ_INPUT_TOKENS,
    GEN_AI_USAGE_CACHE_WRITE_INPUT_TOKENS,
    GEN_AI_USAGE_INPUT_TOKENS,
    GEN_AI_USAGE_OUTPUT_TOKENS,
    GEN_AI_USAGE_REASONING_OUTPUT_TOKENS,
    OJ_AGENT_ERROR_MESSAGE,
    OJ_AGENT_INVOKE_TYPE,
    OJ_AGENT_NAME,
    OJ_ELAPSED_TIME,
    OJ_END_TIME,
    OJ_ERROR,
    OJ_GEN_AI_METADATA,
    OJ_GEN_AI_REASONING_DURATION_MS,
    OJ_GEN_AI_RESPONSE_TPOT_MS,
    OJ_GEN_AI_TRACE_NAME,
    OJ_GEN_AI_USER_ID,
    OJ_INVOKE_ID,
    OJ_LLM_PREV_MESSAGE_COUNT,
    OJ_PARENT_INVOKE_ID,
    OJ_PARENT_NODE_ID,
    OJ_SESSION_ID,
    OJ_START_TIME,
    OJ_STATUS,
    OJ_STREAM_INPUTS,
    OJ_STREAM_OUTPUTS,
    OJ_TRACE_ID,
    OJ_WORKFLOW_COMPONENT_ID,
    OJ_WORKFLOW_COMPONENT_NAME,
    OJ_WORKFLOW_COMPONENT_TYPE,
    OJ_WORKFLOW_ERROR_MESSAGE,
    OJ_WORKFLOW_ID,
    OJ_WORKFLOW_INPUTS,
    OJ_WORKFLOW_INVOKE_DATA,
    OJ_WORKFLOW_NAME,
    OJ_WORKFLOW_OUTPUTS,
)
from tests.conftest_otel import _EXPORTER, _OTEL_TRACER

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _clean_registry_and_exporter():
    TracerHandlerRegistry.clear()
    _EXPORTER.clear()
    yield
    TracerHandlerRegistry.clear()
    _EXPORTER.clear()


# ---------------------------------------------------------------------------
# OtelAgentHandler tests
# ---------------------------------------------------------------------------


class TestOtelAgentHandler:
    async def test_agent_llm_start_creates_span(self):
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        await handler.on_llm_start(
            span=agent_span,
            inputs={"prompt": "hello"},
            instance_info={"class_name": "TestModel"},
        )

        # Span not ended yet — still active
        assert len(_EXPORTER.get_finished_spans()) == 0

        # End the span
        await handler.on_llm_end(span=agent_span, outputs={"response": "world"})

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        s = finished[0]
        assert s.name == "chat TestModel"
        assert s.kind == trace.SpanKind.CLIENT
        assert s.attributes[GEN_AI_REQUEST_MODEL] == "TestModel"
        assert s.attributes[GEN_AI_OPERATION_NAME] == "chat"
        # Span base attributes (field-completion)
        assert OJ_TRACE_ID in s.attributes
        assert OJ_INVOKE_ID in s.attributes
        assert OJ_PARENT_INVOKE_ID in s.attributes
        # Optional session IDs stay absent for legacy callers.
        assert OJ_SESSION_ID not in s.attributes
        assert s.status.status_code == trace.StatusCode.OK

    async def test_agent_span_contains_session_id_when_provided(self):
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)
        TracerHandlerRegistry.register_handler("otel_agent", handler)
        tracer = Tracer(session_id="session-123")
        tracer.init()
        agent_span = tracer.tracer_agent_span_manager.create_agent_span()

        await tracer.trigger(
            TracerHandlerName.TRACE_AGENT.value,
            "on_llm_start",
            span=agent_span,
            inputs={"prompt": "hello"},
            instance_info={"class_name": "TestModel"},
        )
        await tracer.trigger(
            TracerHandlerName.TRACE_AGENT.value,
            "on_llm_end",
            span=agent_span,
            outputs={"response": "world"},
        )

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        assert finished[0].attributes[OJ_SESSION_ID] == "session-123"

    async def test_agent_llm_end_closes_span(self):
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        await handler.on_llm_start(span=agent_span, inputs="hello", instance_info={"class_name": "M"})
        await handler.on_llm_end(span=agent_span, outputs="world")

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        output = json.loads(finished[0].attributes[GEN_AI_OUTPUT_MESSAGES])
        assert output[0]["parts"][0]["content"] == "world"

        # End-time base attributes should be present
        s = finished[0]
        assert OJ_STATUS in s.attributes
        assert OJ_INVOKE_ID in s.attributes
        assert OJ_PARENT_INVOKE_ID in s.attributes
        # end_time / elapsed_time / child_invoke_ids only set when span has values
        assert OJ_TRACE_ID in s.attributes

        # Span should be popped from manager
        assert handler._span_manager.get(agent_span.invoke_id) is None

    async def test_agent_llm_end_cancel_compensation_drops_empty_output_shell(self):
        """Issue #2428: the cancellation compensation payload is a non-None
        container ({"outputs": None}) that normalizes to one partless
        assistant message — no output key must land on the span."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        await handler.on_llm_start(span=agent_span, inputs="hello", instance_info={"class_name": "M"})
        await handler.on_llm_end(span=agent_span, outputs={"outputs": None})

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        assert GEN_AI_OUTPUT_MESSAGES not in finished[0].attributes
        # Compensation is best-effort end, not an error: span still closes OK.
        assert finished[0].status.status_code == trace.StatusCode.OK

    async def test_agent_llm_end_none_outputs_sets_no_output_messages(self):
        """Rail form (outputs=None) never set the key — regression baseline
        for the compensation-form fix above."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        await handler.on_llm_start(span=agent_span, inputs="hello", instance_info={"class_name": "M"})
        await handler.on_llm_end(span=agent_span, outputs=None)

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        assert GEN_AI_OUTPUT_MESSAGES not in finished[0].attributes

    async def test_agent_llm_end_keeps_tool_call_only_messages(self):
        """The partless filter must not drop messages that carry tool calls:
        those fold into parts, so they survive with content=None."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        await handler.on_llm_start(span=agent_span, inputs="hello", instance_info={"class_name": "M"})
        await handler.on_llm_end(
            span=agent_span,
            outputs={
                "outputs": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {"function": {"name": "search", "arguments": "{\"q\": 1}"}}
                    ],
                }
            },
        )

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        output = json.loads(finished[0].attributes[GEN_AI_OUTPUT_MESSAGES])
        assert len(output) == 1
        parts = output[0]["parts"]
        assert parts and parts[0]["type"] == "tool_call"
        assert parts[0]["name"] == "search"

    async def test_agent_llm_end_finalizes_span_when_usage_is_malformed(self):
        """Malformed usage values must not keep the span open.

        ``int("N/A")`` used to raise inside ``_set_llm_response_attrs``; the
        handler swallowed the error and skipped ``_end_and_pop``, so the span
        never ended and stayed registered in the manager.
        """
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)
        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        await handler.on_llm_start(span=agent_span, inputs="hello", instance_info={"class_name": "M"})
        await handler.on_llm_end(
            span=agent_span,
            outputs={"usage_metadata": {"input_tokens": "N/A", "output_tokens": None, "total_cost": ""}},
        )

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        assert handler._span_manager.get(agent_span.invoke_id) is None
        s = finished[0]
        assert s.attributes[GEN_AI_USAGE_INPUT_TOKENS] == 0
        # Usage cost values stay business data only — never span attributes.
        assert "openjiuwen.gen_ai.usage.total_cost" not in s.attributes

    async def test_agent_llm_end_skips_moment_shaped_first_token_time(self):
        """A numeric timestamp is a moment, not a duration, and must not become TTFT."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)
        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        await handler.on_llm_start(span=agent_span, inputs="hello", instance_info={"class_name": "M"})
        await handler.on_llm_end(
            span=agent_span,
            outputs={"usage_metadata": {"first_token_time": "1793198938.1"}},
        )

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        assert GEN_AI_RESPONSE_TIME_TO_FIRST_CHUNK not in finished[0].attributes

    async def test_agent_llm_end_keeps_relative_first_token_time(self):
        """A genuine relative latency keeps flowing into time_to_first_chunk."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)
        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        await handler.on_llm_start(span=agent_span, inputs="hello", instance_info={"class_name": "M"})
        await handler.on_llm_end(
            span=agent_span,
            outputs={"usage_metadata": {"first_token_time": "0.42"}},
        )

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        assert finished[0].attributes[GEN_AI_RESPONSE_TIME_TO_FIRST_CHUNK] == pytest.approx(0.42)

    async def test_agent_llm_end_bounds_ttft_seconds_primary_source(self):
        """The explicit ``ttft_seconds`` field is bounded by the same sanity range."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)
        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        await handler.on_llm_start(span=agent_span, inputs="hello", instance_info={"class_name": "M"})
        await handler.on_llm_end(
            span=agent_span,
            outputs={"usage_metadata": {"ttft_seconds": 1793198938.1}},
        )

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        assert GEN_AI_RESPONSE_TIME_TO_FIRST_CHUNK not in finished[0].attributes

    async def test_agent_llm_error_marks_error(self):
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        await handler.on_llm_start(span=agent_span, inputs=None, instance_info={"class_name": "M"})
        error = RuntimeError("test error")
        await handler.on_llm_error(span=agent_span, error=error)

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        s = finished[0]
        assert s.status.status_code == trace.StatusCode.ERROR
        assert s.attributes[OJ_AGENT_ERROR_MESSAGE] == "test error"
        # Error dict should be present (non-BaseError → fallback error_code)
        assert OJ_ERROR in s.attributes
        assert OJ_STATUS in s.attributes
        assert s.attributes[OJ_STATUS] == "error"

        # Span should be popped from manager
        assert handler._span_manager.get(agent_span.invoke_id) is None

    async def test_agent_parent_child_relation(self):
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        parent_span = span_manager.create_agent_span()
        child_span = span_manager.create_agent_span(parent_span)

        await handler.on_chain_start(
            span=parent_span, inputs=None, instance_info={"class_name": "ParentChain"},
        )
        await handler.on_plugin_start(
            span=child_span, inputs=None, instance_info={"class_name": "ChildTool"},
        )
        await handler.on_plugin_end(span=child_span, outputs="result")
        await handler.on_chain_end(span=parent_span, outputs="done")

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 2

        child = next(s for s in finished if s.name == "execute_tool ChildTool")
        parent = next(s for s in finished if s.name == "chain.ParentChain")

        # Child's parent should point to parent's span_id
        assert child.parent.span_id == parent.context.span_id

    async def test_agent_non_llm_internal_span(self):
        """Plugin, chain, prompt, retriever, evaluator, workflow → INTERNAL span."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()
        # Simulate built-in handler setting invoke_type and name
        agent_span.invoke_type = "plugin"
        agent_span.name = "MyTool"

        await handler.on_plugin_start(
            span=agent_span, inputs=None, instance_info={"class_name": "MyTool"},
        )
        await handler.on_plugin_end(span=agent_span, outputs="ok")

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        assert finished[0].kind == trace.SpanKind.INTERNAL
        assert finished[0].attributes[OJ_AGENT_INVOKE_TYPE] == "plugin"
        assert finished[0].attributes[OJ_AGENT_NAME] == "MyTool"
        # Base attributes present
        assert OJ_INVOKE_ID in finished[0].attributes
        assert OJ_TRACE_ID in finished[0].attributes

    async def test_drop_agent_span_ends_open_retriever_span(self):
        """drop_agent_span closes a span whose end event was never delivered.

        Emitter degradation path (studio retrieval tool): trigger() raised so
        on_retriever_end never ran. The span must be closed with OK status
        plus a drop marker instead of staying half-open.
        """
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        await handler.on_retriever_start(
            span=agent_span,
            inputs={"query": "hello"},
            instance_info={"class_name": "knowledge_retrieval_tool"},
        )
        assert len(_EXPORTER.get_finished_spans()) == 0  # still open

        handler.drop_agent_span(agent_span.invoke_id)

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        s = finished[0]
        # Retrieval span naming follows the GenAI operation convention
        # (this line's deliberate rename; display names differ across
        # release branches — locate by operation attribute, not by name).
        assert s.name == "retrieval"
        assert s.attributes[GEN_AI_OPERATION_NAME] == "retrieval"
        # Business call outcome is unknown; dropped ≠ error
        assert s.status.status_code == trace.StatusCode.OK
        drop_events = [e for e in s.events if e.name == "oj.span.dropped"]
        assert len(drop_events) == 1
        assert drop_events[0].attributes["reason"] == "end event undelivered by emitter"

    async def test_drop_agent_span_unknown_invoke_id_is_noop(self):
        """Dropping an id the handler never saw (or already ended) never raises."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        handler.drop_agent_span("never-existed")
        assert len(_EXPORTER.get_finished_spans()) == 0

    async def test_drop_agent_span_after_normal_end_is_noop(self):
        """A span already ended by on_retriever_end is gone; drop is a no-op."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()
        await handler.on_retriever_start(
            span=agent_span,
            inputs={"query": "hello"},
            instance_info={"class_name": "knowledge_retrieval_tool"},
        )
        await handler.on_retriever_end(span=agent_span, outputs={"document_count": 1})
        assert len(_EXPORTER.get_finished_spans()) == 1

        handler.drop_agent_span(agent_span.invoke_id)  # no raise, no dup span
        assert len(_EXPORTER.get_finished_spans()) == 1

    async def test_agent_llm_prompt_redaction(self):
        """When redaction_enabled=True, inputs are hashed."""
        config = OtelTracerConfig(redaction_enabled=True)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        await handler.on_llm_start(span=agent_span, inputs="secret data", instance_info={"class_name": "M"})
        await handler.on_llm_end(span=agent_span, outputs="secret response")

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        request = json.loads(finished[0].attributes[GEN_AI_INPUT_MESSAGES])
        response = json.loads(finished[0].attributes[GEN_AI_OUTPUT_MESSAGES])
        assert request[0]["parts"][0]["content"].startswith("sha256:")
        assert response[0]["parts"][0]["content"].startswith("sha256:")

    async def test_agent_llm_prompt_completion_split_redaction(self):
        """redact_prompts=False, redact_completions=True: prompt not hashed, completion hashed."""
        config = OtelTracerConfig(redaction_enabled=True, redact_prompts=False, redact_completions=True)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        await handler.on_llm_start(span=agent_span, inputs="visible prompt", instance_info={"class_name": "M"})
        await handler.on_llm_end(span=agent_span, outputs="secret response")

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        # Prompt not hashed (redact_prompts=False overrides redaction_enabled=True)
        request = json.loads(finished[0].attributes[GEN_AI_INPUT_MESSAGES])
        assert request[0]["parts"][0]["content"] == "visible prompt"
        # Completion hashed (redact_completions=True)
        response = json.loads(finished[0].attributes[GEN_AI_OUTPUT_MESSAGES])
        assert response[0]["parts"][0]["content"].startswith("sha256:")

    async def test_agent_llm_inputs_normalized_to_dict(self):
        """Message objects are converted to plain dicts via model_dump().

        Without normalization, the structured request would contain class repr like
        ``SystemMessage(role='system', ...)``.  After normalization it should
        be standard JSON with ``{"role": "...", "content": "..."}`` entries.
        """
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        inputs = {
            "inputs": [
                SystemMessage(role="system", content="you are helpful"),
                UserMessage(role="user", content="hello"),
            ]
        }
        await handler.on_llm_start(span=agent_span, inputs=inputs, instance_info={"class_name": "M"})
        await handler.on_llm_end(span=agent_span, outputs="world")

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        instructions_attr = finished[0].attributes[GEN_AI_SYSTEM_INSTRUCTIONS]
        prompt_attr = finished[0].attributes[GEN_AI_INPUT_MESSAGES]

        # Should be valid JSON, not a Python repr
        instructions = json.loads(instructions_attr)
        parsed = json.loads(prompt_attr)
        assert instructions == [{"type": "text", "content": "you are helpful"}]
        assert len(parsed) == 1
        user_msg = parsed[0]
        assert user_msg["role"] == "user"
        assert user_msg["parts"][0]["content"] == "hello"
        # No Pydantic class repr leaked into the serialized form
        assert "SystemMessage" not in prompt_attr
        assert "UserMessage" not in prompt_attr

    async def test_agent_llm_system_instructions_bypass_attribute_length_cap(self):
        config = OtelTracerConfig(redaction_enabled=False, max_attr_length=8)
        handler = OtelAgentHandler(_OTEL_TRACER, config)
        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()
        system_prompt = "stable-system-prompt-" * 20

        await handler.on_llm_start(
            span=agent_span,
            inputs={
                "inputs": [
                    SystemMessage(role="system", content=system_prompt),
                    UserMessage(role="user", content="long-user-message"),
                ]
            },
            instance_info={"class_name": "M"},
        )
        await handler.on_llm_end(span=agent_span, outputs="done")

        finished = _EXPORTER.get_finished_spans()
        instructions = json.loads(
            finished[0].attributes[GEN_AI_SYSTEM_INSTRUCTIONS]
        )
        messages = json.loads(finished[0].attributes[GEN_AI_INPUT_MESSAGES])
        assert instructions[0]["content"] == system_prompt
        assert "OTel attribute truncated" not in instructions[0]["content"]
        assert "OTel attribute truncated" in messages[0]["parts"][0]["content"]

    async def test_agent_llm_outputs_normalized_to_dict(self):
        """AssistantMessage outputs are converted to plain dicts via model_dump()."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        await handler.on_llm_start(span=agent_span, inputs="hi", instance_info={"class_name": "M"})
        outputs = AssistantMessage(role="assistant", content="world")
        await handler.on_llm_end(span=agent_span, outputs=outputs)

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        completion_attr = finished[0].attributes[GEN_AI_OUTPUT_MESSAGES]

        parsed = json.loads(completion_attr)
        assert parsed[0]["role"] == "assistant"
        assert parsed[0]["parts"][0]["content"] == "world"
        assert "AssistantMessage" not in completion_attr

    async def test_agent_llm_fields_set_when_span_empty(self):
        """When TraceAgentSpan.invoke_type/name are None, handler sets them itself."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        # Create span WITHOUT setting invoke_type/name (simulates OTel handler running first)
        agent_span = span_manager.create_agent_span()

        await handler.on_llm_start(
            span=agent_span,
            inputs="hello",
            instance_info={"class_name": "TestLLM"},
        )
        await handler.on_llm_end(span=agent_span, outputs="world")

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        s = finished[0]
        # Handler should set invoke_type = "llm" when span.invoke_type is None
        assert s.attributes[OJ_AGENT_INVOKE_TYPE] == InvokeType.LLM.value
        # Handler should set name = instance_info.class_name when span.name is None
        assert s.attributes[OJ_AGENT_NAME] == "TestLLM"
        # start_time, end_time, elapsed_time always set (handler-generated when None)
        assert OJ_START_TIME in s.attributes
        assert OJ_END_TIME in s.attributes
        assert OJ_ELAPSED_TIME in s.attributes

    async def test_agent_chain_fields_set_when_span_empty(self):
        """Chain: invoke_type = "chain" when span.invoke_type is None."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        await handler.on_chain_start(
            span=agent_span,
            inputs=None,
            instance_info={"class_name": "TestChain"},
        )
        await handler.on_chain_end(span=agent_span, outputs="done")

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        s = finished[0]
        assert s.attributes[OJ_AGENT_INVOKE_TYPE] == InvokeType.CHAIN.value
        assert s.attributes[OJ_AGENT_NAME] == "TestChain"

    async def test_agent_plugin_fields_set_when_span_empty(self):
        """Plugin: invoke_type = "plugin" when span.invoke_type is None."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        await handler.on_plugin_start(
            span=agent_span,
            inputs=None,
            instance_info={"class_name": "TestTool"},
        )
        await handler.on_plugin_end(span=agent_span, outputs="ok")

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        assert finished[0].attributes[OJ_AGENT_INVOKE_TYPE] == InvokeType.PLUGIN.value
        assert finished[0].attributes[OJ_AGENT_NAME] == "TestTool"

    async def test_agent_plugin_span_contains_session_id_when_provided(self):
        """Tool spans carry the session id stamped on the span by SpanManager."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        agent_span = SpanManager("test-trace-id", session_id="tool-session-123").create_agent_span()

        await handler.on_plugin_start(
            span=agent_span,
            inputs={"query": "hello"},
            instance_info={"class_name": "TestTool"},
        )
        await handler.on_plugin_end(span=agent_span, outputs="ok")

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        assert finished[0].attributes[OJ_SESSION_ID] == "tool-session-123"

    async def test_agent_span_session_id_survives_concurrent_handler_reuse(self):
        """A globally registered handler is shared across sessions; the span-carried
        session id must win over the last one injected via set_session_id()."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)
        handler.set_session_id("other-session")

        agent_span = SpanManager("test-trace-id", session_id="own-session").create_agent_span()

        await handler.on_llm_start(span=agent_span, inputs="hi", instance_info={"class_name": "M"})
        await handler.on_llm_end(span=agent_span, outputs="ok")

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        assert finished[0].attributes[OJ_SESSION_ID] == "own-session"

    async def test_agent_fields_use_span_value_when_present(self):
        """When span already has invoke_type/name (built-in handler ran first), use those values."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()
        # Simulate built-in handler setting invoke_type/name
        agent_span.invoke_type = "llm"
        agent_span.name = "MyLLMModel"

        await handler.on_llm_start(
            span=agent_span,
            inputs="hello",
            instance_info={"class_name": "TestLLM"},
        )
        await handler.on_llm_end(span=agent_span, outputs="world")

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        s = finished[0]
        # Use span.invoke_type = "llm", not the handler-generated value
        assert s.attributes[OJ_AGENT_INVOKE_TYPE] == "llm"
        # Use span.name = "MyLLMModel", not instance_info.class_name
        assert s.attributes[OJ_AGENT_NAME] == "MyLLMModel"


# ---------------------------------------------------------------------------
# OtelWorkflowHandler tests
# ---------------------------------------------------------------------------


class TestOtelAgentHandlerRetriever:
    """Retrieval operation child spans emitted by tool bodies via TracerAgentUtils."""

    async def test_retriever_span_nests_under_open_tool_span(self):
        """The retrieval span emitted inside a tool call parents onto the
        still-open execute_tool span via the ambient OTel context."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()
        tool_span = span_manager.create_agent_span(agent_span)

        await handler.on_plugin_start(
            span=tool_span,
            inputs={"inputs": {"query": "什么是九问"}},
            instance_info={"class_name": "retrieval", "type": "plugin"},
        )

        retrieval_span = span_manager.create_agent_span(None)
        await handler.on_retriever_start(
            span=retrieval_span,
            inputs={"query": "什么是九问"},
            instance_info={"class_name": "retrieval", "type": "retriever"},
        )
        await handler.on_retriever_end(
            span=retrieval_span, outputs={"results": ["doc-a", "doc-b"]}
        )
        await handler.on_plugin_end(span=tool_span, outputs={"outputs": "ok"})

        finished = _EXPORTER.get_finished_spans()
        # Locate spans by operation attribute — display names differ across
        # release branches (tool.<name> vs execute_tool <name>).
        by_op = {s.attributes.get(GEN_AI_OPERATION_NAME): s for s in finished}
        assert set(by_op) == {"execute_tool", "retrieval"}

        retrieval = by_op["retrieval"]
        tool = by_op["execute_tool"]
        assert retrieval.name == "retrieval"
        assert retrieval.kind == trace.SpanKind.INTERNAL
        assert retrieval.attributes[GEN_AI_RETRIEVAL_QUERY_TEXT] == "什么是九问"
        assert list(retrieval.attributes[GEN_AI_RETRIEVAL_DOCUMENTS]) == ["doc-a", "doc-b"]
        # Child-of-tool parenting: the retrieval span ended before the tool
        # span, so the tool span context was the ambient context at start.
        assert retrieval.parent is not None
        assert retrieval.parent.span_id == tool.context.span_id

    async def test_retriever_error_marks_error_and_ends(self):
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        retrieval_span = span_manager.create_agent_span(None)

        await handler.on_retriever_start(
            span=retrieval_span,
            inputs=None,
            instance_info={"class_name": "retrieval", "type": "retriever"},
        )
        await handler.on_retriever_error(span=retrieval_span, error=RuntimeError("kb down"))

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        s = finished[0]
        assert s.name == "retrieval"
        assert s.status.status_code == trace.StatusCode.ERROR
        assert s.attributes[OJ_AGENT_ERROR_MESSAGE] == "kb down"
        # No query inputs → no query attribute.
        assert GEN_AI_RETRIEVAL_QUERY_TEXT not in s.attributes
        assert handler._span_manager.get(retrieval_span.invoke_id) is None

    async def test_retriever_done_without_documents_skips_attribute(self):
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        retrieval_span = span_manager.create_agent_span(None)

        await handler.on_retriever_start(
            span=retrieval_span,
            inputs={"query": "q"},
            instance_info={"class_name": "retrieval", "type": "retriever"},
        )
        # Empty results list → extractor returns None → attribute absent.
        await handler.on_retriever_end(span=retrieval_span, outputs={"results": []})

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        s = finished[0]
        assert s.name == "retrieval"
        assert s.attributes[GEN_AI_RETRIEVAL_QUERY_TEXT] == "q"
        assert GEN_AI_RETRIEVAL_DOCUMENTS not in s.attributes
        assert s.status.status_code == trace.StatusCode.OK

    async def test_retriever_done_without_open_span_is_noop(self):
        """A done/error event whose start never registered a span must not
        raise nor fabricate a span."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        orphan = span_manager.create_agent_span(None)

        await handler.on_retriever_end(span=orphan, outputs={"results": ["x"]})
        await handler.on_retriever_error(span=orphan, error=RuntimeError("late"))

        assert _EXPORTER.get_finished_spans() == []


class TestExplicitParentContext:
    """嵌入侧显式父 refs（parent_span_id/parent_trace_id）优先于逻辑父与环境回退。

    嵌入侧（studio 双写桥）llm span 的逻辑父不在本 handler 的 span manager
    表里，环境回退又被链路中的上下文污染破坏（部署实证：llm span 与 node
    span 并列、误挂死根）。修复：identity 通道显式携带 node span 的
    (trace_id, span_id[, trace_flags])，on_llm_start 据此构造 NonRecordingSpan
    父上下文——显式 > 逻辑 > 环境三级顺序，refs 缺失/非法时逐位回退既有
    解析，行为不变。
    """

    @staticmethod
    def _hex_ids(otel_span):
        ctx = otel_span.get_span_context()
        return f"{ctx.trace_id:032x}", f"{ctx.span_id:016x}"

    async def test_llm_span_parents_onto_explicit_refs(self):
        """refs 齐全 → llm span 落到给定 (trace_id, span_id) 下、同 trace。"""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)
        node_span = _OTEL_TRACER.start_span(name="component.node-llm")
        try:
            trace_hex, span_hex = self._hex_ids(node_span)
            span_manager = SpanManager("test-trace-id")
            agent_span = span_manager.create_agent_span()
            await handler.on_llm_start(
                span=agent_span,
                inputs={"prompt": "hi"},
                instance_info={
                    "class_name": "TestModel",
                    "parent_trace_id": trace_hex,
                    "parent_span_id": span_hex,
                },
            )
        finally:
            node_span.end()
        await handler.on_llm_end(span=agent_span, outputs="ok")

        llm = next(s for s in _EXPORTER.get_finished_spans() if s.name == "chat TestModel")
        assert llm.parent is not None
        assert f"{llm.parent.span_id:016x}" == span_hex
        # 同 trace 才是真嵌套（并列两个 root 不算）
        assert f"{llm.context.trace_id:032x}" == trace_hex

    async def test_llm_span_without_refs_keeps_existing_resolution(self):
        """无 refs（存量调用方）→ 父级解析与修复前逐位一致（无逻辑父→无父）。"""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)
        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()
        await handler.on_llm_start(
            span=agent_span, inputs=None, instance_info={"class_name": "TestModel"}
        )
        await handler.on_llm_end(span=agent_span, outputs="ok")

        llm = next(s for s in _EXPORTER.get_finished_spans() if s.name == "chat TestModel")
        assert llm.parent is None or llm.parent.span_id == 0

    async def test_llm_span_ignores_garbage_refs(self):
        """非法 refs（非 hex / 全零）→ 视同缺失，不打断、不误挂。"""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)
        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()
        await handler.on_llm_start(
            span=agent_span,
            inputs=None,
            instance_info={
                "class_name": "TestModel",
                "parent_trace_id": "zz-not-hex",
                "parent_span_id": "0000000000000000",
            },
        )
        await handler.on_llm_end(span=agent_span, outputs="ok")

        llm = next(s for s in _EXPORTER.get_finished_spans() if s.name == "chat TestModel")
        assert llm.parent is None or llm.parent.span_id == 0

    async def test_explicit_refs_beat_logical_parent(self):
        """refs 与逻辑父并存 → 显式优先（嵌入桥的 node span 不在本表，但顺序必须钉死）。"""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)
        node_span = _OTEL_TRACER.start_span(name="component.node-llm")
        try:
            trace_hex, span_hex = self._hex_ids(node_span)
            span_manager = SpanManager("test-trace-id")
            logical_parent = span_manager.create_agent_span()
            await handler.on_chain_start(
                span=logical_parent, inputs=None, instance_info={"class_name": "LogicalParent"},
            )
            agent_span = span_manager.create_agent_span(logical_parent)
            await handler.on_llm_start(
                span=agent_span,
                inputs=None,
                instance_info={
                    "class_name": "TestModel",
                    "parent_trace_id": trace_hex,
                    "parent_span_id": span_hex,
                },
            )
        finally:
            node_span.end()
        await handler.on_llm_end(span=agent_span, outputs="ok")
        await handler.on_chain_end(span=logical_parent, outputs="done")

        llm = next(s for s in _EXPORTER.get_finished_spans() if s.name == "chat TestModel")
        logical = next(s for s in _EXPORTER.get_finished_spans() if s.name == "chain.LogicalParent")
        assert llm.parent is not None
        assert llm.parent.span_id == int(span_hex, 16)
        assert llm.parent.span_id != logical.context.span_id


class TestOtelWorkflowHandler:
    async def test_workflow_call_start_creates_span(self):
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelWorkflowHandler(_OTEL_TRACER, config)

        # Root workflow root span
        await handler.on_call_start(
            invoke_id="wf_root",
            metadata={"workflow_id": "wf1", "workflow_name": "MyWorkflow", "workflow_version": "1.0"},
            inputs={"input": "test"},
            parent_node_id="",
            session_id="workflow-session-123",
        )

        # Span not finished yet
        assert len(_EXPORTER.get_finished_spans()) == 0

        await handler.on_call_done(invoke_id="wf_root", outputs={"output": "done"})

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        s = finished[0]
        assert s.name == "wf_root"
        assert s.attributes[OJ_WORKFLOW_ID] == "wf1"
        # Base attributes (field-completion)
        assert OJ_TRACE_ID in s.attributes
        assert s.attributes[OJ_SESSION_ID] == "workflow-session-123"
        assert OJ_INVOKE_ID in s.attributes
        assert OJ_PARENT_NODE_ID in s.attributes
        assert OJ_START_TIME in s.attributes
        # end_time / elapsed_time set by _set_workflow_end_attrs in on_call_done
        assert OJ_END_TIME in s.attributes
        assert OJ_ELAPSED_TIME in s.attributes
        assert OJ_STATUS in s.attributes
        assert s.status.status_code == trace.StatusCode.OK

    async def test_workflow_span_omits_session_id_when_absent(self):
        """Callers that never supply a session id keep the pre-existing attribute set."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelWorkflowHandler(_OTEL_TRACER, config)

        await handler.on_call_start(
            invoke_id="wf_root",
            metadata={"workflow_id": "wf1"},
            parent_node_id="",
        )
        await handler.on_call_done(invoke_id="wf_root")

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        assert OJ_SESSION_ID not in finished[0].attributes

    async def test_workflow_span_falls_back_to_injected_session_id(self):
        """Direct callers that omit the per-event id still get the tracer-injected one."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelWorkflowHandler(_OTEL_TRACER, config)
        handler.set_session_id("injected-session")

        await handler.on_call_start(
            invoke_id="wf_root",
            metadata={"workflow_id": "wf1"},
            parent_node_id="",
        )
        await handler.on_call_done(invoke_id="wf_root")

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        assert finished[0].attributes[OJ_SESSION_ID] == "injected-session"

    async def test_workflow_call_done_closes_span(self):
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelWorkflowHandler(_OTEL_TRACER, config)

        await handler.on_call_start(
            invoke_id="wf_root",
            metadata={"workflow_id": "wf1", "workflow_name": "WF"},
            parent_node_id="",
        )
        await handler.on_call_done(invoke_id="wf_root")

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1

        # Span should be popped from manager
        assert handler._span_manager.get("wf_root") is None

    @pytest.mark.parametrize("deferred", [False, True], ids=["started", "deferred"])
    async def test_cancel_only_ends_the_owning_workflow_component(self, deferred):
        handler = OtelWorkflowHandler(_OTEL_TRACER, OtelTracerConfig())
        await handler.on_call_start(
            invoke_id="end",
            session_id="owner",
            metadata={
                "workflow_id": "workflow",
                "component_id": "end",
                "defer_span_start": deferred,
            },
        )
        await handler.on_pre_stream("end", {"value": "started"})

        await handler.on_call_cancel("end", workflow_id="workflow", session_id="other")
        assert not _EXPORTER.get_finished_spans()

        await handler.on_call_cancel("end", workflow_id="workflow", session_id="owner")
        await handler.on_call_cancel("end", workflow_id="workflow", session_id="owner")

        (span,) = _EXPORTER.get_finished_spans()
        assert span.attributes[OJ_STATUS] == NodeStatus.INTERRUPTED.value
        assert "started" in span.attributes[OJ_STREAM_INPUTS]
        assert handler._span_manager.get("end") is None
        assert not handler._span_manager.get_stream_inputs("end")
        assert "end" not in handler._deferred_end_starts
        assert not handler._has_live_spans()

    async def test_workflow_component_type_mapping(self):
        """LLM component → CLIENT span kind, other → INTERNAL."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelWorkflowHandler(_OTEL_TRACER, config)

        # Root workflow span
        await handler.on_call_start(
            invoke_id="wf_root",
            metadata={"workflow_id": "wf1", "workflow_name": "WF"},
            parent_node_id="",
        )

        # LLM component (component_type is type(executor).__name__, e.g. "LLMComponent")
        await handler.on_call_start(
            invoke_id="llm_node",
            metadata={
                "component_id": "llm_node",
                "component_type": "LLMComponent",
                "component_name": "llm",
                "workflow_id": "wf1",
            },
            parent_node_id="",
        )
        await handler.on_call_done(invoke_id="llm_node")
        await handler.on_call_done(invoke_id="wf_root")

        finished = _EXPORTER.get_finished_spans()
        llm_span = next(s for s in finished if s.name == "chat")
        assert llm_span.kind == trace.SpanKind.CLIENT
        # LLM components get gen_ai.operation.name="chat"
        assert llm_span.attributes[GEN_AI_OPERATION_NAME] == "chat"

    async def test_workflow_llm_compound_components_tagged_as_chat(self):
        """IntentDetection / Questioner internally invoke an LLM and are tagged
        with gen_ai.operation.name="chat" so backends can filter all LLM-invoking
        nodes. component_type comes from type(executor).__name__ at runtime.
        Also verifies the "LLM" substring path still matches "LLMComponent".
        """
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelWorkflowHandler(_OTEL_TRACER, config)

        for comp_type, invoke in [
            ("IntentDetectionComponent", "intent_node"),
            ("QuestionerComponent", "questioner_node"),
            ("LLMComponent", "llm_compound_node"),
            ("LLM", "llm_substring_node"),  # substring match path
        ]:
            await handler.on_call_start(
                invoke_id=invoke,
                metadata={
                    "component_id": invoke,
                    "component_type": comp_type,
                    "component_name": invoke,
                    "workflow_id": "wf1",
                },
                parent_node_id="",
            )
            await handler.on_call_done(invoke_id=invoke)

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 4
        for s in finished:
            assert s.kind == trace.SpanKind.CLIENT
            assert s.attributes[GEN_AI_OPERATION_NAME] == "chat"

    async def test_workflow_tool_component_tagged_as_execute_tool(self):
        """ToolExecutable uses the standard execute-tool name and attributes.

        Tool 真名未通过 TracerWorkflowUtils._get_component_metadata 传递下来
        (metadata 中 component_name 实为 node_id)，故不设置 gen_ai.tool.name。
        component_type 用真实运行时值 "ToolExecutable" (type(executor).__name__)。
        """
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelWorkflowHandler(_OTEL_TRACER, config)

        await handler.on_call_start(
            invoke_id="tool_node",
            metadata={
                "component_id": "tool_node",
                "component_type": "ToolExecutable",
                "component_name": "tool_node",
                "workflow_id": "wf1",
            },
            parent_node_id="",
        )
        await handler.on_call_done(invoke_id="tool_node")

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        s = finished[0]
        # Tool components are not LLM → INTERNAL span kind
        assert s.kind == trace.SpanKind.INTERNAL
        assert s.attributes[GEN_AI_OPERATION_NAME] == "execute_tool"
        assert s.name == "execute_tool tool_node"
        assert s.attributes[GEN_AI_TOOL_NAME] == "tool_node"

    async def test_workflow_retrieval_component_tagged_as_retrieval(self):
        """KnowledgeRetrievalExecutable gets the standard retrieval name and
        gen_ai.operation.name="retrieval"; query/documents are projected onto
        gen_ai.retrieval.query.text / gen_ai.retrieval.documents from the
        component inputs/outputs."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelWorkflowHandler(_OTEL_TRACER, config)

        await handler.on_call_start(
            invoke_id="kb_node",
            metadata={
                "component_id": "kb_node",
                "component_type": "KnowledgeRetrievalExecutable",
                "component_name": "kb_node",
                "workflow_id": "wf1",
            },
            inputs={"query": "什么是向量检索"},
            parent_node_id="",
        )
        await handler.on_call_done(
            invoke_id="kb_node",
            outputs={"results": ["doc-1 内容", "doc-2 内容"], "context": "doc-1 内容\ndoc-2 内容"},
        )

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        s = finished[0]
        assert s.kind == trace.SpanKind.INTERNAL
        assert s.name == "retrieval kb_node"
        assert s.attributes[GEN_AI_OPERATION_NAME] == "retrieval"
        assert s.attributes[GEN_AI_RETRIEVAL_QUERY_TEXT] == "什么是向量检索"
        assert list(s.attributes[GEN_AI_RETRIEVAL_DOCUMENTS]) == ["doc-1 内容", "doc-2 内容"]

    async def test_workflow_retrieval_documents_redacted(self):
        """gen_ai.retrieval.documents follows the same redaction policy as
        query.text / workflow.outputs: hashed when redaction_enabled=True,
        never raw document text."""
        config = OtelTracerConfig(redaction_enabled=True)
        handler = OtelWorkflowHandler(_OTEL_TRACER, config)

        await handler.on_call_start(
            invoke_id="kb_node",
            metadata={
                "component_id": "kb_node",
                "component_type": "KnowledgeRetrievalExecutable",
                "component_name": "kb_node",
                "workflow_id": "wf1",
            },
            inputs={"query": "什么是向量检索"},
            parent_node_id="",
        )
        await handler.on_call_done(
            invoke_id="kb_node",
            outputs={"results": ["doc-1 内容", "doc-2 内容"]},
        )

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        docs = list(finished[0].attributes[GEN_AI_RETRIEVAL_DOCUMENTS])
        assert docs[0].startswith("sha256:")
        assert docs[1].startswith("sha256:")
        assert finished[0].attributes[GEN_AI_RETRIEVAL_QUERY_TEXT].startswith("sha256:")

    async def test_workflow_retrieval_query_refreshed_on_pre_invoke(self):
        """Transform callbacks may mutate inputs in place; on_pre_invoke refreshes
        gen_ai.retrieval.query.text together with openjiuwen.workflow.inputs."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelWorkflowHandler(_OTEL_TRACER, config)

        await handler.on_call_start(
            invoke_id="kb_node",
            metadata={
                "component_id": "kb_node",
                "component_type": "KnowledgeRetrievalExecutable",
                "component_name": "kb_node",
                "workflow_id": "wf1",
            },
            inputs={"query": "旧查询"},
            parent_node_id="",
        )
        await handler.on_pre_invoke(
            invoke_id="kb_node",
            inputs={"query": "新查询"},
            component_metadata={
                "component_id": "kb_node",
                "component_type": "KnowledgeRetrievalExecutable",
                "component_name": "kb_node",
                "workflow_id": "wf1",
            },
        )
        await handler.on_call_done(invoke_id="kb_node")

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        assert finished[0].attributes[GEN_AI_RETRIEVAL_QUERY_TEXT] == "新查询"

    async def test_workflow_non_retrieval_component_keeps_generic_name(self):
        """Components whose type carries no "Retrieval" substring keep the generic
        component.<invoke_id> name and get no gen_ai.operation.name tag."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelWorkflowHandler(_OTEL_TRACER, config)

        await handler.on_call_start(
            invoke_id="other_node",
            metadata={
                "component_id": "other_node",
                "component_type": "SomeExecutable",
                "component_name": "other_node",
                "workflow_id": "wf1",
            },
            inputs={"query": "不是检索组件"},
            parent_node_id="",
        )
        await handler.on_call_done(invoke_id="other_node", outputs={"results": ["x"]})

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        s = finished[0]
        assert s.name == "component.other_node"
        assert GEN_AI_OPERATION_NAME not in s.attributes
        assert GEN_AI_RETRIEVAL_QUERY_TEXT not in s.attributes
        assert GEN_AI_RETRIEVAL_DOCUMENTS not in s.attributes

    async def test_workflow_non_llm_internal_span(self):
        """Non-LLM component → INTERNAL span kind."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler2 = OtelWorkflowHandler(_OTEL_TRACER, config)

        await handler2.on_call_start(
            invoke_id="wf_root2",
            metadata={"workflow_id": "wf2"},
            parent_node_id="",
        )
        await handler2.on_call_start(
            invoke_id="start_node",
            metadata={
                "component_id": "start_node",
                "component_type": "Start",
                "component_name": "start",
                "workflow_id": "wf2",
            },
            parent_node_id="",
        )
        await handler2.on_call_done(invoke_id="start_node")
        await handler2.on_call_done(invoke_id="wf_root2")

        finished = _EXPORTER.get_finished_spans()
        start_span = next(s for s in finished if s.name == "component.start_node")
        assert start_span.kind == trace.SpanKind.INTERNAL

    async def test_workflow_attributes_set(self):
        """Workflow component attributes are correctly set on the span."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelWorkflowHandler(_OTEL_TRACER, config)

        await handler.on_call_start(
            invoke_id="wf_root",
            metadata={"workflow_id": "wf1", "workflow_name": "MyWF", "workflow_version": "2.0"},
            parent_node_id="",
        )
        await handler.on_call_start(
            invoke_id="comp1",
            metadata={
                "component_id": "comp1",
                "component_type": "Tool",
                "component_name": "tool1",
                "workflow_id": "wf1",
            },
            parent_node_id="",
        )
        await handler.on_call_done(invoke_id="comp1")
        await handler.on_call_done(invoke_id="wf_root")

        finished = _EXPORTER.get_finished_spans()
        comp_span = next(s for s in finished if s.name == "execute_tool tool1")
        assert comp_span.attributes[OJ_WORKFLOW_COMPONENT_ID] == "comp1"
        assert comp_span.attributes[OJ_WORKFLOW_COMPONENT_TYPE] == "Tool"

    async def test_workflow_invoke_error_marks_error(self):
        """on_invoke with exception → ERROR status and span end."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelWorkflowHandler(_OTEL_TRACER, config)

        await handler.on_call_start(
            invoke_id="wf_root",
            metadata={"workflow_id": "wf1"},
            parent_node_id="",
        )
        await handler.on_invoke(
            invoke_id="wf_root",
            exception=RuntimeError("wf failed"),
        )

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        s = finished[0]
        assert s.status.status_code == trace.StatusCode.ERROR
        assert s.attributes[OJ_WORKFLOW_ERROR_MESSAGE] == "wf failed"
        # Error dict and status
        assert OJ_ERROR in s.attributes
        assert s.attributes[OJ_STATUS] == "error"
        # end_time / elapsed_time set by _set_workflow_end_attrs in error path
        assert OJ_END_TIME in s.attributes
        assert OJ_ELAPSED_TIME in s.attributes

    async def test_workflow_invoke_graph_interrupt_marks_interrupted(self):
        """on_invoke with GraphInterrupt → OJ_STATUS=interrupted, NOT OTel ERROR.

        Mirrors builtin TraceWorkflowHandler: GraphInterrupt is a control-flow
        signal (e.g. QuestionerComponent pending user input), not a failure.
        The span must NOT carry StatusCode.ERROR / OJ_ERROR, but should still
        record the interrupt payload for debuggability and close cleanly.
        """
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelWorkflowHandler(_OTEL_TRACER, config)

        await handler.on_call_start(
            invoke_id="questioner",
            metadata={"component_id": "questioner", "component_type": "QuestionerExecutable", "workflow_id": "wf1"},
            parent_node_id="",
        )
        interrupt_exc = GraphInterrupt(Interrupt({"wait_for": "user_input"}))
        await handler.on_invoke(
            invoke_id="questioner",
            exception=interrupt_exc,
        )

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        s = finished[0]
        # Interrupt is not a failure — OTel span status stays default (UNSET), not ERROR
        assert s.status.status_code != trace.StatusCode.ERROR
        # openjiuwen.status reflects interrupt semantics
        assert s.attributes[OJ_STATUS] == NodeStatus.INTERRUPTED.value
        # Must NOT write OJ_ERROR (would imply a real failure)
        assert OJ_ERROR not in s.attributes
        # Interrupt payload still recorded for debugging (non-error semantics)
        assert OJ_WORKFLOW_ERROR_MESSAGE in s.attributes
        # Span still closes cleanly with end attrs
        assert OJ_END_TIME in s.attributes
        assert OJ_ELAPSED_TIME in s.attributes

    async def test_workflow_invoke_buffers_data(self):
        """on_invoke_data is buffered and flushed as span attribute on on_call_done."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelWorkflowHandler(_OTEL_TRACER, config)

        await handler.on_call_start(
            invoke_id="comp1",
            metadata={"component_id": "comp1", "component_type": "Tool", "workflow_id": "wf1"},
            parent_node_id="",
        )
        await handler.on_invoke(invoke_id="comp1", on_invoke_data={"step": 1})
        await handler.on_invoke(invoke_id="comp1", on_invoke_data={"step": 2})
        await handler.on_call_done(invoke_id="comp1")

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        assert OJ_WORKFLOW_INVOKE_DATA in finished[0].attributes

    async def test_workflow_stream_buffers_flushed(self):
        """stream_inputs and stream_outputs are buffered and flushed as span attributes."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelWorkflowHandler(_OTEL_TRACER, config)

        await handler.on_call_start(
            invoke_id="comp1",
            metadata={"component_id": "comp1", "component_type": "LLM", "workflow_id": "wf1"},
            parent_node_id="",
        )
        await handler.on_pre_stream(invoke_id="comp1", chunk={"text": "hello"})
        await handler.on_pre_stream(invoke_id="comp1", chunk={"text": "world"})
        await handler.on_post_stream(invoke_id="comp1", chunk={"text": "response"})
        await handler.on_call_done(invoke_id="comp1")

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        assert OJ_STREAM_INPUTS in finished[0].attributes
        assert OJ_STREAM_OUTPUTS in finished[0].attributes

    async def test_exception_safety(self):
        """Handler exceptions do not propagate to business flow."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        # on_llm_end with a span that was never started should be silently handled
        await handler.on_llm_end(span=agent_span, outputs="test")
        # No exception raised, test passes

    async def test_workflow_sub_workflow_parent_child(self):
        """Sub-workflow root span's parent = host component span."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelWorkflowHandler(_OTEL_TRACER, config)

        # 1. Root workflow root span
        await handler.on_call_start(
            invoke_id="wf_root",
            metadata={"workflow_id": "wf1", "workflow_name": "RootWF"},
            parent_node_id="",
        )

        # 2. Host component (llm_node) under root workflow
        await handler.on_call_start(
            invoke_id="llm_node",
            metadata={
                "component_id": "llm_node",
                "component_type": "LLM",
                "component_name": "llm",
                "workflow_id": "wf1",
            },
            parent_node_id="",
        )

        # 3. Sub-workflow root under llm_node (parent_node_id = llm_node's node_id)
        await handler.on_call_start(
            invoke_id="sub_wf_root",
            metadata={"workflow_id": "wf2", "workflow_name": "SubWF"},
            parent_node_id="llm_node",
        )

        # 4. End all spans
        await handler.on_call_done(invoke_id="sub_wf_root")
        await handler.on_call_done(invoke_id="llm_node")
        await handler.on_call_done(invoke_id="wf_root")

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 3

        root_wf = next(s for s in finished if s.name == "wf_root")
        host_comp = next(s for s in finished if s.name == "chat")
        sub_wf = next(s for s in finished if s.name == "sub_wf_root")

        # root_wf has no parent (or zero span_id parent)
        assert root_wf.parent is None or root_wf.parent.span_id == 0

        # host_comp's parent = root_wf
        assert host_comp.parent.span_id == root_wf.context.span_id

        # sub_wf's parent = host_comp (via _component_spans lookup)
        assert sub_wf.parent.span_id == host_comp.context.span_id

    async def test_workflow_component_inside_sub_workflow_parent(self):
        """Component inside sub-workflow resolves parent to host component span
        via _component_spans fallback (sub-workflows don't trigger trace_workflow_start)."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelWorkflowHandler(_OTEL_TRACER, config)

        # 1. Root workflow root span
        await handler.on_call_start(
            invoke_id="wf_root",
            metadata={"workflow_id": "wf1", "workflow_name": "RootWF"},
            parent_node_id="",
        )

        # 2. Host component (sub_wf_node) under root workflow
        await handler.on_call_start(
            invoke_id="sub_wf_node",
            metadata={
                "component_id": "sub_wf_node",
                "component_type": "sub_workflow",
                "component_name": "sub_wf",
                "workflow_id": "wf1",
            },
            parent_node_id="",
        )

        # 3. Start node inside sub-workflow
        #    parent_node_id = "sub_wf_node" (SubWorkflowSession.executable_id())
        #    This is the exact scenario where _resolve_parent_context used to return None
        #    because _layer_root_spans has no key "sub_wf_node".
        #    Now it falls back to _component_spans["sub_wf_node"].
        await handler.on_call_start(
            invoke_id="sub_wf_node.start",
            metadata={
                "component_id": "start",
                "component_type": "Start",
                "component_name": "start",
                "workflow_id": "wf2",
            },
            parent_node_id="sub_wf_node",
        )

        # 4. LLM node inside sub-workflow (same parent_node_id)
        await handler.on_call_start(
            invoke_id="sub_wf_node.llm",
            metadata={
                "component_id": "llm",
                "component_type": "LLM",
                "component_name": "llm",
                "workflow_id": "wf2",
            },
            parent_node_id="sub_wf_node",
        )

        # 5. End all spans in reverse order
        await handler.on_call_done(invoke_id="sub_wf_node.llm")
        await handler.on_call_done(invoke_id="sub_wf_node.start")
        await handler.on_call_done(invoke_id="sub_wf_node")
        await handler.on_call_done(invoke_id="wf_root")

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 4

        root_wf = next(s for s in finished if s.name == "wf_root")
        host_comp = next(s for s in finished if s.name == "component.sub_wf_node")
        start_node = next(s for s in finished if s.name == "component.sub_wf_node.start")
        llm_node = next(s for s in finished if s.name == "chat")

        # root_wf — top level
        assert root_wf.parent is None or root_wf.parent.span_id == 0

        # host_comp's parent = root_wf
        assert host_comp.parent.span_id == root_wf.context.span_id

        # start_node and llm_node inside sub-workflow → parent = host_comp
        # (via _component_spans fallback, not _layer_root_spans)
        assert start_node.parent.span_id == host_comp.context.span_id
        assert llm_node.parent.span_id == host_comp.context.span_id
# ===========================================================================
# Supplementary tests for issues B/C/D
# ===========================================================================


class TestRefreshInputsAttribute:
    """Test _refresh_inputs_attribute (Problem C: memory variable inputs showing None).

    When transform callbacks (e.g. resolve_global_vars_transform) mutate the
    inputs dict in place after on_pre_invoke, the OTel attribute should reflect
    the post-transform values.
    """

    @pytest.fixture(autouse=True)
    def _setup(self):
        _EXPORTER.clear()
        self.handler = OtelWorkflowHandler(_OTEL_TRACER, OtelTracerConfig(redaction_enabled=False))

    async def test_refresh_inputs_after_mutation(self):
        """Inputs mutated after on_pre_invoke should appear in span attributes."""
        invoke_id = "node_1"
        await self.handler.on_call_start(
            invoke_id=invoke_id,
            metadata={
                "component_id": "node_1",
                "component_type": "LLM",
                "workflow_id": "wf1",
            },
        )
        # Simulate on_pre_invoke with initial inputs (memory vars as None)
        initial_inputs = {"query": "hello", "CHAT_HISTORY": None, "selfname": None}
        await self.handler.on_pre_invoke(invoke_id=invoke_id, inputs=initial_inputs, component_metadata={})

        # Transform callback mutates inputs in place (resolves memory vars)
        initial_inputs["CHAT_HISTORY"] = [{"role": "user", "content": "hi"}]
        initial_inputs["selfname"] = "test_user"

        # on_call_done should re-serialize inputs with resolved values
        await self.handler.on_call_done(invoke_id=invoke_id, outputs={"result": "ok"})

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        span = finished[0]
        inputs_attr = span.attributes.get("openjiuwen.workflow.inputs")
        assert "CHAT_HISTORY" in inputs_attr
        assert "test_user" in inputs_attr
        assert "None" not in inputs_attr or inputs_attr.count("None") == 0

    async def test_refresh_inputs_with_no_inputs(self):
        """When inputs is None, refresh should be a no-op."""
        invoke_id = "node_2"
        await self.handler.on_call_start(
            invoke_id=invoke_id,
            metadata={
                "component_id": "node_2",
                "component_type": "Start",
                "workflow_id": "wf1",
            },
        )
        # on_call_done without on_pre_invoke (no inputs stored)
        await self.handler.on_call_done(invoke_id=invoke_id, outputs={})

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        # Should not crash, span should exist without inputs attribute
        span = finished[0]
        assert span is not None


class TestComponentSpansInvokeIdKey:
    """Test _component_spans using invoke_id as key (Problem B part 2).

    Previously _component_spans used component_id as key, causing collisions
    when the same component was invoked multiple times (e.g. in loops).
    Now uses invoke_id to ensure uniqueness.
    """

    @pytest.fixture(autouse=True)
    def _setup(self):
        _EXPORTER.clear()
        self.handler = OtelWorkflowHandler(_OTEL_TRACER, OtelTracerConfig())

    async def test_multiple_invocations_same_component_id(self):
        """Same component_id with different invoke_ids should not collide."""
        # First invocation
        await self.handler.on_call_start(
            invoke_id="node_1_inv_1",
            metadata={
                "component_id": "node_1",
                "component_type": "LLM",
                "workflow_id": "wf1",
            },
        )
        await self.handler.on_call_done(invoke_id="node_1_inv_1", outputs={})

        # Second invocation with same component_id but different invoke_id
        await self.handler.on_call_start(
            invoke_id="node_1_inv_2",
            metadata={
                "component_id": "node_1",
                "component_type": "LLM",
                "workflow_id": "wf1",
            },
        )
        await self.handler.on_call_done(invoke_id="node_1_inv_2", outputs={})

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 2
        # Both spans should exist independently
        invoke_ids = {s.attributes.get(OJ_INVOKE_ID) for s in finished}
        assert invoke_ids == {"node_1_inv_1", "node_1_inv_2"}

    async def test_leftover_component_span_ended_on_workflow_failure(self, monkeypatch):
        """A component span still open when its workflow fails must be fully
        cleaned up by on_invoke's defensive _component_spans loop: end + detach +
        _span_manager pop. Dropping only the index entry would leak the span and
        its ambient-context token, and leave the manager entry unreachable for
        the stale-session cleanup safety net."""
        detached = []
        orig_detach = OtelWorkflowHandler._detach_state

        def _spy_detach(state):
            detached.append(state)
            orig_detach(state)

        monkeypatch.setattr(OtelWorkflowHandler, "_detach_state", staticmethod(_spy_detach))

        await self.handler.on_call_start(
            invoke_id="wf_root",
            metadata={"workflow_id": "wf1"},
            parent_node_id="",
        )
        await self.handler.on_call_start(
            invoke_id="kb_node",
            metadata={
                "component_id": "kb_node",
                "component_type": "KnowledgeRetrievalExecutable",
                "component_name": "kb_node",
                "workflow_id": "wf1",
            },
            inputs={"query": "q"},
            parent_node_id="",
        )
        comp_state = self.handler._component_spans["kb_node"]
        assert comp_state.context_token is not None  # attach is active on component spans
        # Defensive-loop condition: state.invoke_id equals the failing workflow's
        # invoke_id (component created under the workflow's id).
        comp_state.invoke_id = "wf_root"

        await self.handler.on_invoke(invoke_id="wf_root", exception=RuntimeError("wf failed"))

        names = {s.name for s in _EXPORTER.get_finished_spans()}
        assert "wf_root" in names  # root ended via the normal error path
        assert "retrieval kb_node" in names  # component ended by the cleanup loop
        assert self.handler._span_manager.get("kb_node") is None
        assert not self.handler._component_spans
        assert comp_state in detached  # ambient context token released


class TestWorkflowIsolation:
    """Test workflow isolation via workflow_id field (Problem B part 3).

    When a new workflow starts with a different workflow_id, it takes over
    the shared node-map slot. A still-recording previous run, including one
    in the same session, stays in ``_span_manager`` until its own end,
    cancel, or drop.
    """

    @pytest.fixture(autouse=True)
    def _setup(self):
        _EXPORTER.clear()
        self.handler = OtelWorkflowHandler(_OTEL_TRACER, OtelTracerConfig())

    async def test_different_workflow_id_cleans_stale_context(self):
        """New workflow_id should clean old _layer_root_spans and _component_spans."""
        # First workflow
        await self.handler.on_call_start(
            invoke_id="wf1_root",
            metadata={"workflow_id": "wf1", "workflow_name": "Workflow 1"},
        )
        await self.handler.on_call_done(invoke_id="wf1_root", outputs={})

        # Second workflow with different workflow_id
        await self.handler.on_call_start(
            invoke_id="wf2_root",
            metadata={"workflow_id": "wf2", "workflow_name": "Workflow 2"},
        )

        # Internal state should be cleaned
        assert "wf1_root" not in self.handler._layer_root_spans
        assert self.handler._component_spans == {}

        await self.handler.on_call_done(invoke_id="wf2_root", outputs={})

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 2

    async def test_interrupted_workflow_switch_ends_orphan_spans(self):
        """A finished root is released on the next workflow_id; an in-flight one is not.

        Starting a new workflow alone must not force-end spans that are still
        recording. Once the previous root has stopped recording, leftovers in
        the node maps and ``_span_manager`` are ended so they do not accumulate.
        """
        await self.handler.on_call_start(
            invoke_id="wf1_root",
            metadata={"workflow_id": "wf1", "workflow_name": "Workflow 1"},
        )
        await self.handler.on_call_start(
            invoke_id="wf1_comp",
            metadata={
                "workflow_id": "wf1",
                "component_id": "node_a",
                "component_type": "llm",
                "component_name": "llm-node",
            },
            parent_node_id="wf1_root",
        )
        assert len(self.handler._span_manager) == 2
        root = self.handler._span_manager.get("wf1_root")
        comp = self.handler._span_manager.get("wf1_comp")
        assert root.span.is_recording()
        assert comp.span.is_recording()

        # Root already finished (cancel/error ended it) but the component is
        # still an orphan in the manager. The next workflow may release it.
        root.span.end()
        assert not root.span.is_recording()

        await self.handler.on_call_start(
            invoke_id="wf2_root",
            metadata={"workflow_id": "wf2", "workflow_name": "Workflow 2"},
        )

        assert self.handler._span_manager.get("wf1_root") is None
        assert self.handler._span_manager.get("wf1_comp") is None
        assert len(self.handler._span_manager) == 1
        assert self.handler._span_manager.get("wf2_root") is not None
        assert self.handler._span_manager.get("wf2_root").span.is_recording()

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) >= 2
        # Previous run's spans must have been ended, not left recording.
        recording_ids = [
            invoke_id
            for invoke_id in self.handler._span_manager.invoke_ids()
            if self.handler._span_manager.get(invoke_id).span.is_recording()
        ]
        assert recording_ids == ["wf2_root"], recording_ids

        await self.handler.on_call_done(invoke_id="wf2_root", outputs={})

    @pytest.mark.parametrize("session_id", [None, "sess-s"], ids=["no-session", "same-session"])
    async def test_many_interrupted_workflows_do_not_grow_span_manager(self, session_id):
        """Cancelled runs must not accumulate; a new workflow_id does not force-end them.

        ``session_id=None`` falls back to the handler session and is the
        same-session case. on_call_cancel finishes the previous execution
        before the next one starts.
        """
        for i in range(20):
            if i:
                await self.handler.on_call_cancel(
                    f"wf{i - 1}_root",
                    workflow_id=f"wf{i - 1}",
                    session_id=session_id,
                )
            await self.handler.on_call_start(
                invoke_id=f"wf{i}_root",
                metadata={"workflow_id": f"wf{i}", "workflow_name": f"Workflow {i}"},
                session_id=session_id,
            )
            await self.handler.on_call_start(
                invoke_id=f"wf{i}_comp",
                metadata={
                    "workflow_id": f"wf{i}",
                    "component_id": "node_a",
                    "component_type": "llm",
                    "component_name": "llm-node",
                },
                parent_node_id=f"wf{i}_root",
                session_id=session_id,
            )
        # Only the latest execution should remain in the manager (root + component).
        assert len(self.handler._span_manager) == 2
        assert set(self.handler._span_manager.invoke_ids()) == {"wf19_root", "wf19_comp"}

    async def test_on_call_cancel_finishes_remaining_spans_of_workflow(self):
        await self.handler.on_call_start(
            invoke_id="wf1_root",
            metadata={"workflow_id": "wf1", "workflow_name": "Workflow 1"},
            session_id="sess-1",
        )
        await self.handler.on_call_start(
            invoke_id="wf1_comp",
            metadata={
                "workflow_id": "wf1",
                "component_id": "node_a",
                "component_type": "llm",
                "component_name": "llm-node",
            },
            parent_node_id="wf1_root",
            session_id="sess-1",
        )
        await self.handler.on_call_cancel("wf1_root", workflow_id="wf1", session_id="sess-1")
        assert len(self.handler._span_manager) == 0
        finished = _EXPORTER.get_finished_spans()
        assert len(finished) >= 2

    async def test_other_session_run_keeps_recording_across_workflow_switch(self):
        """会话 A 在途时会话 B 启动另一 workflow_id：A 的 span 不得被结束或摘掉。

        OtelWorkflowHandler 是进程级单例。切换 workflow_id 的清理若不限定范围，
        会把会话 A 仍在 ``_span_manager`` 里 recording 的 span 直接 end 掉，
        A 之后就无法再以 OK + outputs 正常收尾。
        """
        self.handler = OtelWorkflowHandler(_OTEL_TRACER, OtelTracerConfig(redaction_enabled=False))
        await self.handler.on_call_start(
            invoke_id="wfA_root",
            metadata={"workflow_id": "wfA", "workflow_name": "Workflow A"},
            session_id="sess-a",
        )
        await self.handler.on_call_start(
            invoke_id="wfA_comp",
            metadata={
                "workflow_id": "wfA",
                "component_id": "node_a",
                "component_type": "llm",
                "component_name": "llm-node",
            },
            parent_node_id="wfA_root",
            session_id="sess-a",
        )
        session_a = (
            self.handler._span_manager.get("wfA_root"),
            self.handler._span_manager.get("wfA_comp"),
        )

        # 会话 B 在同一 handler 上启动另一个 workflow_id
        await self.handler.on_call_start(
            invoke_id="wfB_root",
            metadata={"workflow_id": "wfB", "workflow_name": "Workflow B"},
            session_id="sess-b",
        )

        # B 自己的 span 正常创建并占住根槽位
        assert self.handler._span_manager.get("wfB_root") is not None
        assert self.handler._layer_root_spans[""].invoke_id == "wfB_root"
        # A 的 span 既没被结束，也没被摘掉
        assert self.handler._span_manager.get("wfA_root") is session_a[0]
        assert self.handler._span_manager.get("wfA_comp") is session_a[1]
        assert all(state.span.is_recording() for state in session_a)
        assert not _EXPORTER.get_finished_spans()

        # A 按原路径收尾：OK + outputs
        await self.handler.on_call_done(invoke_id="wfA_comp", outputs={"answer": "comp-out"})
        await self.handler.on_call_done(invoke_id="wfA_root", outputs={"answer": "root-out"})

        finished = _EXPORTER.get_finished_spans()
        assert {s.attributes[OJ_INVOKE_ID] for s in finished} == {"wfA_root", "wfA_comp"}
        outputs = {s.attributes[OJ_INVOKE_ID]: s.attributes[OJ_WORKFLOW_OUTPUTS] for s in finished}
        assert "root-out" in outputs["wfA_root"]
        assert "comp-out" in outputs["wfA_comp"]
        for s in finished:
            assert s.status.status_code == trace.StatusCode.OK
            assert s.attributes[OJ_STATUS] == NodeStatus.FINISH.value
            assert "oj.span.dropped" not in [e.name for e in s.events]
        # B 的 span 仍在途
        assert self.handler._span_manager.invoke_ids() == ["wfB_root"]
        assert self.handler._span_manager.get("wfB_root").span.is_recording()

    async def test_same_session_run_keeps_recording_across_workflow_switch(self):
        """同一会话里 wfB 启动时，仍在途的 wfA 不得被结束或摘掉。

        工作流会话继承 agent 的 session_id，并行的 workflow 工具因此共用
        同一个 session。切换 workflow_id 不能因为 session 相同就强关上一次
        仍在 recording 的 span，否则 wfA 的 on_call_done 写不进 outputs / OK。
        """
        self.handler = OtelWorkflowHandler(_OTEL_TRACER, OtelTracerConfig(redaction_enabled=False))
        await self.handler.on_call_start(
            invoke_id="wfA_root",
            metadata={"workflow_id": "wfA", "workflow_name": "Workflow A"},
            session_id="sess-s",
        )
        await self.handler.on_call_start(
            invoke_id="wfA_comp",
            metadata={
                "workflow_id": "wfA",
                "component_id": "node_a",
                "component_type": "llm",
                "component_name": "llm-node",
            },
            parent_node_id="wfA_root",
            session_id="sess-s",
        )
        session_a = (
            self.handler._span_manager.get("wfA_root"),
            self.handler._span_manager.get("wfA_comp"),
        )

        await self.handler.on_call_start(
            invoke_id="wfB_root",
            metadata={"workflow_id": "wfB", "workflow_name": "Workflow B"},
            session_id="sess-s",
        )

        assert self.handler._span_manager.get("wfB_root") is not None
        assert self.handler._layer_root_spans[""].invoke_id == "wfB_root"
        assert self.handler._span_manager.get("wfA_root") is session_a[0]
        assert self.handler._span_manager.get("wfA_comp") is session_a[1]
        assert all(state.span.is_recording() for state in session_a)
        assert not _EXPORTER.get_finished_spans()
        for state in session_a:
            assert "oj.span.dropped" not in [e.name for e in state.span.events]

        await self.handler.on_call_done(invoke_id="wfA_comp", outputs={"answer": "comp-out"})
        await self.handler.on_call_done(invoke_id="wfA_root", outputs={"answer": "root-out"})

        finished = _EXPORTER.get_finished_spans()
        assert {s.attributes[OJ_INVOKE_ID] for s in finished} == {"wfA_root", "wfA_comp"}
        outputs = {s.attributes[OJ_INVOKE_ID]: s.attributes[OJ_WORKFLOW_OUTPUTS] for s in finished}
        assert "root-out" in outputs["wfA_root"]
        assert "comp-out" in outputs["wfA_comp"]
        for s in finished:
            assert s.status.status_code == trace.StatusCode.OK
            assert s.attributes[OJ_STATUS] == NodeStatus.FINISH.value
            assert "oj.span.dropped" not in [e.name for e in s.events]
        assert self.handler._span_manager.invoke_ids() == ["wfB_root"]
        assert self.handler._span_manager.get("wfB_root").span.is_recording()

    @pytest.mark.parametrize("slot", ["held-by-b", "released"], ids=["slot-held-by-b", "slot-released"])
    async def test_component_after_vacating_root_slot_stays_under_own_root(self, slot):
        """让出 "" 根槽位的会话再起组件：父仍是自己的根，trace_id 不变。

        会话 B 的根占住 ``_layer_root_spans[""]`` 后，会话 A 后续
        ``parent_node_id == ""`` 的组件事件若仍取共享槽位，就会挂到 B 的
        trace 下，A 自己的根则在 ``_span_manager`` 里孤立到结束。
        """
        self.handler = OtelWorkflowHandler(_OTEL_TRACER, OtelTracerConfig(redaction_enabled=False))
        await self.handler.on_call_start(
            invoke_id="wfA_root",
            metadata={"workflow_id": "wfA", "workflow_name": "Workflow A"},
            session_id="sess-a",
        )
        root_a = self.handler._span_manager.get("wfA_root")
        # 不同会话跑在各自的 task 里，环境上下文互不相干；B 的根在自己的上下文中起
        token = otel_context.attach(otel_context.Context())
        try:
            await self.handler.on_call_start(
                invoke_id="wfB_root",
                metadata={"workflow_id": "wfB", "workflow_name": "Workflow B"},
                session_id="sess-b",
            )
        finally:
            otel_context.detach(token)
        root_b = self.handler._span_manager.get("wfB_root")
        assert root_b.span.context.trace_id != root_a.span.context.trace_id
        if slot == "released":
            # B 的根先结束，"" 槽位空出；A 的根只剩 manager 里那份，仍在 recording
            await self.handler.on_call_done(invoke_id="wfB_root", outputs={})
            assert "" not in self.handler._layer_root_spans
        else:
            assert self.handler._layer_root_spans[""] is root_b

        await self.handler.on_call_start(
            invoke_id="wfA_comp",
            metadata={
                "workflow_id": "wfA",
                "component_id": "node_a",
                "component_type": "llm",
                "component_name": "llm-node",
            },
            parent_node_id="",
            session_id="sess-a",
        )

        comp_a = self.handler._span_manager.get("wfA_comp")
        assert comp_a is not None
        assert comp_a.span.parent is not None
        assert comp_a.span.parent.span_id == root_a.span.context.span_id
        assert comp_a.span.context.trace_id == root_a.span.context.trace_id
        assert comp_a.span.context.trace_id != root_b.span.context.trace_id

        # A 按原路径收尾，导出的组件 span 同样挂在 A 的根下
        await self.handler.on_call_done(invoke_id="wfA_comp", outputs={"answer": "comp-out"})
        await self.handler.on_call_done(invoke_id="wfA_root", outputs={"answer": "root-out"})
        finished = _EXPORTER.get_finished_spans()
        (span_comp,) = [s for s in finished if s.attributes[OJ_INVOKE_ID] == "wfA_comp"]
        (span_root_a,) = [s for s in finished if s.attributes[OJ_INVOKE_ID] == "wfA_root"]
        assert span_comp.parent is not None
        assert span_comp.parent.span_id == span_root_a.context.span_id
        assert span_comp.context.trace_id == span_root_a.context.trace_id
        for s in (span_root_a, span_comp):
            assert s.status.status_code == trace.StatusCode.OK
            assert "oj.span.dropped" not in [e.name for e in s.events]
        assert self.handler._span_manager.invoke_ids() == (["wfB_root"] if slot == "held-by-b" else [])

    async def test_same_session_switch_ends_only_its_own_previous_run(self):
        """同一会话切换 workflow_id 不再强关仍在途的上一次执行，也不波及别的会话。"""
        # 会话 A 的执行在途
        await self.handler.on_call_start(
            invoke_id="wfA_root",
            metadata={"workflow_id": "wfA", "workflow_name": "Workflow A"},
            session_id="sess-a",
        )
        session_a_root = self.handler._span_manager.get("wfA_root")

        # 会话 S 先跑 wf1
        await self.handler.on_call_start(
            invoke_id="wf1_root",
            metadata={"workflow_id": "wf1", "workflow_name": "Workflow 1"},
            session_id="sess-s",
        )
        await self.handler.on_call_start(
            invoke_id="wf1_comp",
            metadata={
                "workflow_id": "wf1",
                "component_id": "node_a",
                "component_type": "llm",
                "component_name": "llm-node",
            },
            parent_node_id="wf1_root",
            session_id="sess-s",
        )
        # 会话 S 再启动 wf2：wf1 仍在途，只让出槽位，不结束、不摘掉
        await self.handler.on_call_start(
            invoke_id="wf2_root",
            metadata={"workflow_id": "wf2", "workflow_name": "Workflow 2"},
            session_id="sess-s",
        )

        assert set(self.handler._span_manager.invoke_ids()) == {
            "wfA_root", "wf1_root", "wf1_comp", "wf2_root",
        }
        assert self.handler._span_manager.get("wfA_root") is session_a_root
        assert session_a_root.span.is_recording()
        assert self.handler._span_manager.get("wf1_root").span.is_recording()
        assert self.handler._span_manager.get("wf1_comp").span.is_recording()
        assert self.handler._layer_root_spans[""].invoke_id == "wf2_root"
        assert not _EXPORTER.get_finished_spans()
        for invoke_id in ("wfA_root", "wf1_root", "wf1_comp"):
            state = self.handler._span_manager.get(invoke_id)
            assert "oj.span.dropped" not in [e.name for e in state.span.events]

    @pytest.mark.parametrize("rebind", ["set_trace_id", "set_session_id"])
    async def test_rebind_cleanup_spares_other_session_manager_spans(self, rebind):
        """无 live map span 时的重绑清理不得误伤别的会话仍在 manager 中的在途 span。"""
        # 会话 A 在途；会话 B 的根把 A 的节点映射挤出去，A 的 span 只留在 manager 里
        await self.handler.on_call_start(
            invoke_id="wfA_root",
            metadata={"workflow_id": "wfA", "workflow_name": "Workflow A"},
            session_id="sess-a",
        )
        await self.handler.on_call_start(
            invoke_id="wfB_root",
            metadata={"workflow_id": "wfB", "workflow_name": "Workflow B"},
            session_id="sess-b",
        )
        await self.handler.on_call_done(invoke_id="wfB_root", outputs={})
        assert not self.handler._has_live_spans()
        session_a_root = self.handler._span_manager.get("wfA_root")
        assert session_a_root.span.is_recording()

        getattr(self.handler, rebind)("another-tracer-binding")

        assert self.handler._span_manager.get("wfA_root") is session_a_root
        assert session_a_root.span.is_recording()
        await self.handler.on_call_done(invoke_id="wfA_root", outputs={"answer": "done"})
        (span_a,) = [
            s for s in _EXPORTER.get_finished_spans()
            if s.attributes[OJ_INVOKE_ID] == "wfA_root"
        ]
        assert span_a.status.status_code == trace.StatusCode.OK
        assert OJ_WORKFLOW_OUTPUTS in span_a.attributes

    async def test_drop_workflow_spans_spares_other_session_manager_spans(self):
        """drop_workflow_spans 只强关当前跟踪的映射，不碰别的会话留在 manager 里的在途 span。"""
        await self.handler.on_call_start(
            invoke_id="wfA_root",
            metadata={"workflow_id": "wfA", "workflow_name": "Workflow A"},
            session_id="sess-a",
        )
        await self.handler.on_call_start(
            invoke_id="wfB_root",
            metadata={"workflow_id": "wfB", "workflow_name": "Workflow B"},
            session_id="sess-b",
        )
        session_a_root = self.handler._span_manager.get("wfA_root")

        self.handler.drop_workflow_spans()

        dropped = _EXPORTER.get_finished_spans()
        assert [s.attributes[OJ_INVOKE_ID] for s in dropped] == ["wfB_root"]
        assert "oj.span.dropped" in [e.name for e in dropped[0].events]
        assert self.handler._layer_root_spans == {}
        assert self.handler._component_spans == {}
        assert self.handler._span_manager.get("wfA_root") is session_a_root
        assert session_a_root.span.is_recording()


class TestSessionRebindDuringLiveRun:
    """Foreign session/trace rebind mid-run must not wipe the live run's maps.

    部署实证缺陷③的结构性成因：嵌入侧每次模型调用都新建裸会话，其
    Tracer.init() 向全局注册的 WF handler 扇出 set_trace_id/set_session_id；
    原逻辑见到不同 id 即 _cleanup_stale_spans，清空 _layer_root_spans/
    _component_spans 并强关在途 span——后续组件（end）逻辑父查找落空，落
    环境回退误挂到 llm span 上。守卫语义：工作流仍有 span 在录制时忽略
    外来重绑（缓存与映射不动），跑完后再按原语义重绑/清理。
    """

    @pytest.fixture(autouse=True)
    def _setup(self):
        _EXPORTER.clear()
        self.handler = OtelWorkflowHandler(_OTEL_TRACER, OtelTracerConfig())

    async def test_foreign_rebind_keeps_end_parent(self):
        """外来重绑打在运行中：end 组件仍须挂在 wf 根下，而非环境里的 llm span。"""
        await self.handler.on_call_start(
            invoke_id="wf_root",
            metadata={"workflow_id": "wf-1", "workflow_name": "demo"},
        )
        await self.handler.on_call_start(
            invoke_id="node_llm",
            metadata={
                "workflow_id": "wf-1",
                "component_id": "node_llm",
                "component_type": "llm",
                "component_name": "llm-node",
            },
            parent_node_id="wf_root",
        )
        root_span = self.handler._layer_root_spans["wf_root"].span
        llm_state = self.handler._component_spans["node_llm"]
        # 部署形态：llm 组件 span 在途且是环境当前 span（组件执行期 attach）
        token = otel_context.attach(trace.set_span_in_context(llm_state.span))
        try:
            # 嵌入裸会话 Tracer.init() 扇出：随机 trace id + 不同 session id
            self.handler.set_trace_id("3f2a8c1d" * 4)
            self.handler.set_session_id("embedded-bare-session")

            # 多轮续链缓存也不得被外来重绑打掉
            assert self.handler._cached_root_ctx is not None

            await self.handler.on_call_start(
                invoke_id="node_end",
                metadata={
                    "workflow_id": "wf-1",
                    "component_id": "node_end",
                    "component_type": "end",
                    "component_name": "end-node",
                },
                parent_node_id="wf_root",
            )
        finally:
            otel_context.detach(token)

        end_span = self.handler._component_spans["node_end"].span
        assert end_span.parent is not None
        assert end_span.parent.span_id == root_span.context.span_id

    async def test_foreign_rebind_defers_until_run_ends(self):
        """守卫只延迟不吞掉：跑完后同一外来 session id 照常完成重绑。"""
        await self.handler.on_call_start(
            invoke_id="wf_root",
            metadata={"workflow_id": "wf-1", "workflow_name": "demo"},
        )
        await self.handler.on_call_start(
            invoke_id="node_llm",
            metadata={
                "workflow_id": "wf-1",
                "component_id": "node_llm",
                "component_type": "llm",
            },
            parent_node_id="wf_root",
        )

        self.handler.set_session_id("embedded-bare-session")
        assert self.handler._cached_session_id != "embedded-bare-session"

        await self.handler.on_call_done(invoke_id="node_llm", outputs={})
        await self.handler.on_call_done(invoke_id="wf_root", outputs={})

        self.handler.set_session_id("embedded-bare-session")
        assert self.handler._cached_session_id == "embedded-bare-session"

    async def test_drop_workflow_spans_unblocks_rebind(self):
        """泄漏兜底：span 永不结束时守卫永久短路重绑；drop_workflow_spans
        强关泄漏 span（带 drop 标记事件）并解锁后续重绑。"""
        await self.handler.on_call_start(
            invoke_id="wf_root",
            metadata={"workflow_id": "wf-1", "workflow_name": "demo"},
        )
        leaked = self.handler._layer_root_spans["wf_root"].span

        # 泄漏形态：end/on_call_done 永不到达，守卫把外来重绑永久短路
        self.handler.set_session_id("embedded-bare-session")
        assert self.handler._cached_session_id != "embedded-bare-session"

        self.handler.drop_workflow_spans()

        assert leaked.end_time is not None
        assert "oj.span.dropped" in [e.name for e in leaked.events]
        assert self.handler._layer_root_spans == {}
        assert self.handler._component_spans == {}

        # 解锁后同一外来 session id 照常完成重绑
        self.handler.set_session_id("embedded-bare-session")
        assert self.handler._cached_session_id == "embedded-bare-session"


class TestMultiRoundConversationTraceContinuity:
    """Test multi-round conversation trace continuity (Problem B core fix).

    When a conversation has multiple rounds, the second round should pick up
    the first round's context so sub-workflows can find their parent.
    """

    @pytest.fixture(autouse=True)
    def _setup(self):
        _EXPORTER.clear()
        self.handler = OtelWorkflowHandler(_OTEL_TRACER, OtelTracerConfig())

    async def test_second_round_continues_same_trace(self):
        """Second round continues the same trace within the same session.

        The handler caches the OTel context from the first root span and
        reuses it for subsequent root spans, ensuring all spans within the
        same execution share one OTel trace.
        """
        # Round 1: root workflow with a component
        await self.handler.on_call_start(
            invoke_id="round1_root",
            metadata={"workflow_id": "wf1", "workflow_name": "Round 1"},
        )
        await self.handler.on_call_start(
            invoke_id="round1_comp",
            metadata={
                "component_id": "comp1",
                "component_type": "LLM",
                "workflow_id": "wf1",
            },
            parent_node_id="",
        )
        await self.handler.on_call_done(invoke_id="round1_comp", outputs={})
        await self.handler.on_call_done(invoke_id="round1_root", outputs={})

        # Round 2: same workflow_id, same session (continues trace)
        await self.handler.on_call_start(
            invoke_id="round2_root",
            metadata={"workflow_id": "wf1", "workflow_name": "Round 2"},
        )

        # _layer_root_spans should be updated to round2_root
        assert "" in self.handler._layer_root_spans
        assert self.handler._layer_root_spans[""].invoke_id == "round2_root"

        await self.handler.on_call_done(invoke_id="round2_root", outputs={})

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 3

        # Verify round2_root continues the same trace as round1
        round1_spans = [s for s in finished if s.attributes.get("openjiuwen.invoke_id") == "round1_root"]
        round2_spans = [s for s in finished if s.attributes.get("openjiuwen.invoke_id") == "round2_root"]
        assert len(round1_spans) == 1
        assert len(round2_spans) == 1
        assert round2_spans[0].parent is not None, "round2_root should have a parent span from round1"
        # Both rounds share the same OTel trace
        assert round1_spans[0].context.trace_id == round2_spans[0].context.trace_id, \
            "round2_root should share the same OTel trace as round1_root"

    async def test_new_session_clears_cached_context(self):
        """A new session should clear cached context, starting a fresh trace."""
        # Session 1: create root span
        self.handler.set_session_id("session_1")
        await self.handler.on_call_start(
            invoke_id="s1_root",
            metadata={"workflow_id": "wf1", "workflow_name": "Session 1"},
        )
        await self.handler.on_call_done(invoke_id="s1_root", outputs={})

        # Session 2: new session clears cache
        self.handler.set_session_id("session_2")
        await self.handler.on_call_start(
            invoke_id="s2_root",
            metadata={"workflow_id": "wf1", "workflow_name": "Session 2"},
        )
        await self.handler.on_call_done(invoke_id="s2_root", outputs={})

        finished = _EXPORTER.get_finished_spans()
        s1_spans = [s for s in finished if s.attributes.get("openjiuwen.invoke_id") == "s1_root"]
        s2_spans = [s for s in finished if s.attributes.get("openjiuwen.invoke_id") == "s2_root"]
        assert len(s1_spans) == 1
        assert len(s2_spans) == 1
        # Different sessions get different traces
        assert s1_spans[0].context.trace_id != s2_spans[0].context.trace_id, \
            "Different sessions should have different OTel traces"


# ---------------------------------------------------------------------------
# GenAI semantic-convention attribute additions (issue #1833)
# ---------------------------------------------------------------------------


class TestGenAiSemconvAttrs:
    """Covers request params, identity attrs, response/usage/cost, tool, error.type."""

    async def test_llm_start_sets_request_params_and_message_count(self):
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        await handler.on_llm_start(
            span=agent_span,
            inputs={"messages": ["m1", "m2"]},
            instance_info={
                "class_name": "TestModel",
                "request_params": {
                    "temperature": 0.7,
                    "top_p": 0.9,
                    "top_k": 40,
                    "max_tokens": 4096,
                    "stop_sequences": ["END"],
                    "reasoning_level": "high",
                },
                "message_count": 3,
            },
        )
        await handler.on_llm_end(span=agent_span, outputs=None)

        s = _EXPORTER.get_finished_spans()[0]
        assert s.attributes[GEN_AI_REQUEST_TEMPERATURE] == 0.7
        assert s.attributes[GEN_AI_REQUEST_TOP_P] == 0.9
        assert s.attributes[GEN_AI_REQUEST_TOP_K] == 40
        assert s.attributes[GEN_AI_REQUEST_MAX_TOKENS] == 4096
        assert list(s.attributes[GEN_AI_REQUEST_STOP_SEQUENCES]) == ["END"]
        assert s.attributes[GEN_AI_REQUEST_REASONING_LEVEL] == "high"
        assert s.attributes[OJ_LLM_PREV_MESSAGE_COUNT] == 3

    async def test_llm_start_sets_agent_identity_attrs(self):
        """agent_id / name / description / conversation_id / user_id /
        metadata ride the same instance_info block from
        OtelRail._build_common_info."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        await handler.on_llm_start(
            span=agent_span,
            inputs=None,
            instance_info={
                "class_name": "TestModel",
                "agent_id": "card-1",
                "agent_name": "HelperAgent",
                "agent_description": "A helper",
                "conversation_id": "sess-42",
                "user_id": "u-9",
                "metadata": {"user_id": "u-9", "channel": "web"},
            },
        )
        await handler.on_llm_end(span=agent_span, outputs=None)

        s = _EXPORTER.get_finished_spans()[0]
        assert s.attributes[GEN_AI_AGENT_ID] == "card-1"
        # Executing agent name — distinct from the span entity (the model).
        assert s.attributes[GEN_AI_AGENT_NAME] == "HelperAgent"
        assert s.attributes[GEN_AI_AGENT_DESCRIPTION] == "A helper"
        assert s.attributes[GEN_AI_CONVERSATION_ID] == "sess-42"
        assert s.attributes[OJ_GEN_AI_USER_ID] == "u-9"
        assert json.loads(s.attributes[OJ_GEN_AI_METADATA]) == {"user_id": "u-9", "channel": "web"}

    async def test_llm_start_sets_workflow_identity_attrs(self):
        """Decorator-forwarded identity adds workflow_id/workflow_name;
        component_* keys are deliberately excluded — the backend's shell
        discriminator must not appear on inner llm spans."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        await handler.on_llm_start(
            span=agent_span,
            inputs=None,
            instance_info={
                "class_name": "TestModel",
                "workflow_id": "wf-7",
                "workflow_name": "triage-flow",
                "component_id": "comp-1",
                "component_name": "llm-node",
                "metadata": {"origin": "decorator"},
            },
        )
        await handler.on_llm_end(span=agent_span, outputs=None)

        s = _EXPORTER.get_finished_spans()[0]
        assert s.attributes[OJ_WORKFLOW_ID] == "wf-7"
        assert s.attributes[OJ_WORKFLOW_NAME] == "triage-flow"
        assert OJ_WORKFLOW_COMPONENT_ID not in s.attributes
        assert json.loads(s.attributes[OJ_GEN_AI_METADATA]) == {"origin": "decorator"}

    async def test_agent_identity_workflow_keys_and_metadata_first_writer_wins(self):
        """workflow_id/workflow_name/metadata are write-if-absent: a second
        identity forward must not clobber the start-time values."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span = _OTEL_TRACER.start_span(name="identity-probe")
        span.set_attribute(OJ_WORKFLOW_ID, "wf-first")
        span.set_attribute(OJ_GEN_AI_METADATA, json.dumps({"origin": "first"}))

        handler._set_agent_identity_attrs(
            span,
            {
                "workflow_id": "wf-second",
                "workflow_name": "late-flow",
                "metadata": {"origin": "second"},
            },
        )

        assert span.attributes[OJ_WORKFLOW_ID] == "wf-first"
        # Absent keys are still written.
        assert span.attributes[OJ_WORKFLOW_NAME] == "late-flow"
        assert json.loads(span.attributes[OJ_GEN_AI_METADATA]) == {"origin": "first"}
        span.end()

    async def test_llm_span_decorator_capability_constant(self):
        """Embedding applications (agent-studio's trace-compat gate) probe
        this constant to decide whether decorator-measured llm spans are safe
        to emit; the attribute missing means an older handler build."""
        assert OtelAgentHandler.LLM_SPAN_DECORATOR_CAPABILITY >= 1

    async def test_llm_start_without_params_sets_no_request_attrs(self):
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        await handler.on_llm_start(
            span=agent_span, inputs=None, instance_info={"class_name": "M"},
        )
        await handler.on_llm_end(span=agent_span, outputs=None)

        s = _EXPORTER.get_finished_spans()[0]
        assert GEN_AI_REQUEST_TEMPERATURE not in s.attributes
        assert OJ_LLM_PREV_MESSAGE_COUNT not in s.attributes

    async def test_llm_end_extracts_response_usage_attrs(self):
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        await handler.on_llm_start(
            span=agent_span, inputs=None, instance_info={"class_name": "M"},
        )
        message = AssistantMessage(
            content="answer",
            finish_reason="stop",
            usage_metadata=UsageMetadata(
                model_name="claude-test",
                input_tokens=11,
                output_tokens=22,
                cache_read_tokens=5,
                cache_creation_input_tokens=7,
                reasoning_tokens=3,
                input_cost=0.001,
                output_cost=0.002,
                total_cost=0.003,
            ),
        )
        # OtelRail wraps the response in {"outputs": ...}
        await handler.on_llm_end(span=agent_span, outputs={"outputs": message})

        s = _EXPORTER.get_finished_spans()[0]
        assert list(s.attributes[GEN_AI_RESPONSE_FINISH_REASONS]) == ["stop"]
        assert s.attributes[GEN_AI_RESPONSE_MODEL] == "claude-test"
        assert s.attributes[GEN_AI_USAGE_INPUT_TOKENS] == 11
        assert s.attributes[GEN_AI_USAGE_OUTPUT_TOKENS] == 22
        assert s.attributes[GEN_AI_USAGE_CACHE_READ_INPUT_TOKENS] == 5
        assert s.attributes[GEN_AI_USAGE_CACHE_WRITE_INPUT_TOKENS] == 7
        assert s.attributes[GEN_AI_USAGE_REASONING_OUTPUT_TOKENS] == 3
        # Usage cost values stay business data only — never span attributes.
        for key in ("openjiuwen.gen_ai.usage.total_cost",
                    "openjiuwen.gen_ai.usage.input_cost",
                    "openjiuwen.gen_ai.usage.output_cost"):
            assert key not in s.attributes

    async def test_llm_end_reads_usage_sibling_of_chunk_list(self):
        """Decorator-measured streams: usage rides the container next to
        "outputs" as a sibling; the chunk list itself cannot carry usage and
        must not abort the read (baseline gap: a non-dict unwrapped obj
        early-returned before any usage extraction)."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        await handler.on_llm_start(
            span=agent_span, inputs=None, instance_info={"class_name": "M"},
        )
        await handler.on_llm_end(
            span=agent_span,
            outputs={
                "outputs": [{"content": "to"}, {"content": "ken"}],
                "usage_metadata": {
                    "model_name": "stream-test",
                    "input_tokens": 4,
                    "output_tokens": 2,
                    "ttft_seconds": 0.42,
                    "inter_token_latency_ms": 12.5,
                },
            },
        )

        s = _EXPORTER.get_finished_spans()[0]
        assert s.attributes[GEN_AI_RESPONSE_MODEL] == "stream-test"
        assert s.attributes[GEN_AI_USAGE_INPUT_TOKENS] == 4
        assert s.attributes[GEN_AI_USAGE_OUTPUT_TOKENS] == 2
        assert s.attributes[GEN_AI_RESPONSE_TIME_TO_FIRST_CHUNK] == pytest.approx(0.42)
        assert s.attributes[OJ_GEN_AI_RESPONSE_TPOT_MS] == pytest.approx(12.5)
        # A chunk list carries no finish_reason — skipped, not fatal.
        assert GEN_AI_RESPONSE_FINISH_REASONS not in s.attributes

    async def test_llm_end_sibling_usage_takes_precedence_over_embedded(self):
        """The sibling is the decorator's freshest snapshot; a usage embedded
        on the message (stale or provider-reported) must not win."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        await handler.on_llm_start(
            span=agent_span, inputs=None, instance_info={"class_name": "M"},
        )
        message = AssistantMessage(
            content="answer",
            finish_reason="stop",
            usage_metadata=UsageMetadata(model_name="embedded", input_tokens=1, output_tokens=1),
        )
        await handler.on_llm_end(
            span=agent_span,
            outputs={
                "outputs": message,
                "usage_metadata": {"model_name": "sibling", "input_tokens": 9, "output_tokens": 8},
            },
        )

        s = _EXPORTER.get_finished_spans()[0]
        assert s.attributes[GEN_AI_RESPONSE_MODEL] == "sibling"
        assert s.attributes[GEN_AI_USAGE_INPUT_TOKENS] == 9
        assert s.attributes[GEN_AI_USAGE_OUTPUT_TOKENS] == 8
        # finish_reason still read off the message itself.
        assert list(s.attributes[GEN_AI_RESPONSE_FINISH_REASONS]) == ["stop"]

    async def test_llm_end_unwraps_outputs_container_into_content(self):
        """The {"outputs": AssistantMessage} wrapper must not swallow content."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        await handler.on_llm_start(
            span=agent_span, inputs=None, instance_info={"class_name": "M"},
        )
        message = AssistantMessage(content="final answer")
        await handler.on_llm_end(span=agent_span, outputs={"outputs": message})

        s = _EXPORTER.get_finished_spans()[0]
        payload = json.loads(s.attributes[GEN_AI_OUTPUT_MESSAGES])
        assert payload[0]["role"] == "assistant"
        assert payload[0]["parts"][0]["content"] == "final answer"

    async def test_llm_end_cache_read_falls_back_to_cache_tokens(self):
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        await handler.on_llm_start(
            span=agent_span, inputs=None, instance_info={"class_name": "M"},
        )
        message = AssistantMessage(
            content="x",
            usage_metadata=UsageMetadata(input_tokens=1, output_tokens=1, cache_tokens=9),
        )
        await handler.on_llm_end(span=agent_span, outputs=message)

        s = _EXPORTER.get_finished_spans()[0]
        assert s.attributes[GEN_AI_USAGE_CACHE_READ_INPUT_TOKENS] == 9

    async def test_plugin_start_sets_tool_semconv_attrs(self):
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        tool_span = span_manager.create_agent_span()

        await handler.on_plugin_start(
            span=tool_span,
            inputs={"name": "echo", "type": "function"},
            instance_info={
                "class_name": "echo",
                "tool_type": "function",
                "agent_name": "HelperAgent",
                "tool_call_id": "call-1",
            },
        )
        await handler.on_plugin_end(span=tool_span, outputs="ok")

        s = _EXPORTER.get_finished_spans()[0]
        assert s.name == "execute_tool echo"
        assert s.attributes[GEN_AI_TOOL_NAME] == "echo"
        assert s.attributes[GEN_AI_TOOL_TYPE] == "function"
        assert s.attributes[GEN_AI_TOOL_CALL_ID] == "call-1"
        assert s.attributes[GEN_AI_AGENT_NAME] == "HelperAgent"
        assert s.attributes[GEN_AI_OPERATION_NAME] == "execute_tool"

    async def test_error_type_set_for_plain_and_base_error(self):
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        await handler.on_llm_start(
            span=agent_span, inputs=None, instance_info={"class_name": "M"},
        )
        await handler.on_llm_error(span=agent_span, error=RuntimeError("boom"))

        s = _EXPORTER.get_finished_spans()[0]
        # error.type carries the exception class name (OTel standard string form)
        assert s.attributes[ERROR_TYPE] == "RuntimeError"

        # BaseError carries its own classification code
        _EXPORTER.clear()
        base_error = build_error(OJStatusCode.TOOL_EXECUTION_ERROR, reason="tool failed")
        agent_span2 = span_manager.create_agent_span()
        await handler.on_llm_start(
            span=agent_span2, inputs=None, instance_info={"class_name": "M"},
        )
        await handler.on_llm_error(span=agent_span2, error=base_error)

        s2 = _EXPORTER.get_finished_spans()[0]
        assert s2.attributes[ERROR_TYPE] == type(base_error).__name__

    async def test_chain_start_sets_agent_identity_attrs(self):
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        await handler.on_chain_start(
            span=agent_span,
            inputs=None,
            instance_info={
                "class_name": "MyAgent",
                "type": "agent",
                "agent_id": "abc123",
                "agent_name": "MyAgent",
                "agent_description": "Root agent",
                "conversation_id": "sess-7",
                "user_id": "u-1",
                "metadata": {"user_id": "u-1"},
            },
        )
        await handler.on_chain_end(span=agent_span, outputs=None)

        s = _EXPORTER.get_finished_spans()[0]
        assert s.attributes[GEN_AI_AGENT_ID] == "abc123"
        assert s.attributes[GEN_AI_AGENT_NAME] == "MyAgent"
        assert s.attributes[GEN_AI_AGENT_DESCRIPTION] == "Root agent"
        assert s.attributes[GEN_AI_CONVERSATION_ID] == "sess-7"
        assert s.attributes[OJ_GEN_AI_USER_ID] == "u-1"
        assert json.loads(s.attributes[OJ_GEN_AI_METADATA]) == {"user_id": "u-1"}

    async def test_chain_start_without_agent_id_omits_attr(self):
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        await handler.on_chain_start(
            span=agent_span,
            inputs=None,
            instance_info={"class_name": "MyAgent", "type": "agent"},
        )
        await handler.on_chain_end(span=agent_span, outputs=None)

        s = _EXPORTER.get_finished_spans()[0]
        assert GEN_AI_AGENT_ID not in s.attributes

    async def test_retriever_start_sets_top_k(self):
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        retriever_span = span_manager.create_agent_span()

        await handler.on_retriever_start(
            span=retriever_span,
            inputs={"query": "hello", "top_k": 5, "data_source_id": "kb-7"},
            instance_info={"class_name": "kb"},
        )
        await handler.on_retriever_end(span=retriever_span, outputs=None)

        s = _EXPORTER.get_finished_spans()[0]
        assert s.attributes[GEN_AI_RETRIEVAL_TOP_K] == 5
        assert s.attributes[GEN_AI_DATA_SOURCE_ID] == "kb-7"

    async def test_provider_name_and_trace_name_on_llm_span(self):
        """gen_ai.provider.name rides every span; trace name prefers the
        rail-forwarded agent_name, falling back to the model name."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        await handler.on_llm_start(
            span=agent_span,
            inputs=None,
            instance_info={"class_name": "TestModel", "agent_name": "MyAgent"},
        )
        await handler.on_llm_end(span=agent_span, outputs=None)

        s = _EXPORTER.get_finished_spans()[0]
        assert s.attributes[GEN_AI_PROVIDER_NAME] == "openjiuwen"
        assert s.attributes[OJ_GEN_AI_TRACE_NAME] == "MyAgent"

    async def test_trace_name_falls_back_to_entity_name(self):
        """Without an agent_name (direct callers) the span entity name wins."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        await handler.on_chain_start(
            span=agent_span,
            inputs=None,
            instance_info={"class_name": "MyChain", "type": "agent"},
        )
        await handler.on_chain_end(span=agent_span, outputs=None)

        s = _EXPORTER.get_finished_spans()[0]
        assert s.attributes[GEN_AI_PROVIDER_NAME] == "openjiuwen"
        assert s.attributes[OJ_GEN_AI_TRACE_NAME] == "MyChain"

    async def test_llm_end_sets_zero_usage_values(self):
        """Present-but-zero usage facts are recorded, not skipped."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        await handler.on_llm_start(
            span=agent_span, inputs=None, instance_info={"class_name": "M"},
        )
        message = AssistantMessage(content="x", usage_metadata=UsageMetadata())
        await handler.on_llm_end(span=agent_span, outputs=message)

        s = _EXPORTER.get_finished_spans()[0]
        assert s.attributes[GEN_AI_USAGE_INPUT_TOKENS] == 0
        assert s.attributes[GEN_AI_USAGE_OUTPUT_TOKENS] == 0
        assert s.attributes[GEN_AI_RESPONSE_MODEL] == ""

    async def test_llm_end_sets_streaming_and_reasoning_latency(self):
        """first_token_time parses to time_to_first_chunk; the *_ms latency
        keys flow through raw-dict usage payloads schema-transparently."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        await handler.on_llm_start(
            span=agent_span, inputs=None, instance_info={"class_name": "M"},
        )
        message = AssistantMessage(
            content="x",
            usage_metadata=UsageMetadata(first_token_time="0.35"),
        )
        await handler.on_llm_end(span=agent_span, outputs=message)

        s = _EXPORTER.get_finished_spans()[0]
        assert s.attributes[GEN_AI_RESPONSE_TIME_TO_FIRST_CHUNK] == pytest.approx(0.35)
        # Declared schema has no producer for these yet — absent, not zero.
        assert OJ_GEN_AI_RESPONSE_TPOT_MS not in s.attributes
        assert OJ_GEN_AI_REASONING_DURATION_MS not in s.attributes

        # Raw-dict callers (and future UsageMetadata fields) flow through.
        _EXPORTER.clear()
        agent_span2 = span_manager.create_agent_span()
        await handler.on_llm_start(
            span=agent_span2, inputs=None, instance_info={"class_name": "M"},
        )
        raw = {
            "outputs": {
                "usage_metadata": {
                    # Legacy producer key (agent-studio usage payload) — the
                    # attribute is the converged tpot_ms either way.
                    "inter_token_latency_ms": 12.5,
                    "reasoning_duration_ms": 300.0,
                }
            }
        }
        await handler.on_llm_end(span=agent_span2, outputs=raw)

        s2 = _EXPORTER.get_finished_spans()[0]
        assert s2.attributes[OJ_GEN_AI_RESPONSE_TPOT_MS] == pytest.approx(12.5)
        assert s2.attributes[OJ_GEN_AI_REASONING_DURATION_MS] == pytest.approx(300.0)

        # Canonical payload key writes the same single attribute.
        _EXPORTER.clear()
        agent_span3 = span_manager.create_agent_span()
        await handler.on_llm_start(
            span=agent_span3, inputs=None, instance_info={"class_name": "M"},
        )
        raw3 = {"outputs": {"usage_metadata": {"tpot_ms": 7.5}}}
        await handler.on_llm_end(span=agent_span3, outputs=raw3)

        s3 = _EXPORTER.get_finished_spans()[0]
        assert s3.attributes[OJ_GEN_AI_RESPONSE_TPOT_MS] == pytest.approx(7.5)

    async def test_llm_end_malformed_latency_skips_attrs_not_finalization(self):
        """A malformed latency value (str / list off a raw-dict caller) must
        skip its attribute, never raise into on_llm_end — an exception there
        would abort _set_end_attrs/_end_and_pop and the span would never end."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        await handler.on_llm_start(
            span=agent_span, inputs=None, instance_info={"class_name": "M"},
        )
        raw = {
            "outputs": {
                "usage_metadata": {
                    "input_tokens": 1,
                    "output_tokens": 2,
                    "inter_token_latency_ms": "not-a-number",
                    "reasoning_duration_ms": ["bad"],
                }
            }
        }
        await handler.on_llm_end(span=agent_span, outputs=raw)

        s = _EXPORTER.get_finished_spans()[0]
        assert OJ_GEN_AI_RESPONSE_TPOT_MS not in s.attributes
        assert OJ_GEN_AI_REASONING_DURATION_MS not in s.attributes
        # Finalization survived: end attrs set, span closed, manager drained.
        assert OJ_END_TIME in s.attributes
        assert handler._span_manager.get(agent_span.invoke_id) is None

    async def test_llm_end_reads_ttft_from_the_explicit_ttft_seconds_field(self):
        """`gen_ai.response.time_to_first_chunk` 的主数据源是 `ttft_seconds`。

        这是本 PR 的核心行为：react_agent 只写 `ttft_seconds`，若 handler 键名写错（例如
        `usage.get("ttft")`）或又退回只读 `first_token_time`，生产上每条流式 LLM span 都会
        静默丢掉 TTFC 属性。零延迟必须落成 0.0——旧实现 `or ""` 会把 0.0 当空值丢掉。
        """
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        await handler.on_llm_start(
            span=agent_span, inputs=None, instance_info={"class_name": "M"},
        )
        message = AssistantMessage(
            content="x",
            usage_metadata=UsageMetadata(ttft_seconds=0.42),
        )
        await handler.on_llm_end(span=agent_span, outputs=message)

        s = _EXPORTER.get_finished_spans()[0]
        assert s.attributes[GEN_AI_RESPONSE_TIME_TO_FIRST_CHUNK] == pytest.approx(0.42)

        # 零延迟：写成 0.0，而不是被当成「没给」而跳过属性。
        _EXPORTER.clear()
        zero_span = span_manager.create_agent_span()
        await handler.on_llm_start(
            span=zero_span, inputs=None, instance_info={"class_name": "M"},
        )
        await handler.on_llm_end(
            span=zero_span,
            outputs=AssistantMessage(
                content="x",
                usage_metadata=UsageMetadata(ttft_seconds=0.0),
            ),
        )

        s_zero = _EXPORTER.get_finished_spans()[0]
        assert s_zero.attributes[GEN_AI_RESPONSE_TIME_TO_FIRST_CHUNK] == 0.0

    async def test_llm_end_prefers_ttft_seconds_over_legacy_first_token_time(self):
        """两者同时存在时取 `ttft_seconds`；`first_token_time` 只在它缺省时兜底。

        `first_token_time` 按契约是「首 token 时刻」（时间戳字符串）；把它当延迟解析只是
        历史遗留。优先级写反时本用例转红。
        """
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        await handler.on_llm_start(
            span=agent_span, inputs=None, instance_info={"class_name": "M"},
        )
        await handler.on_llm_end(
            span=agent_span,
            outputs=AssistantMessage(
                content="x",
                usage_metadata=UsageMetadata(
                    ttft_seconds=0.35,
                    first_token_time="9.99",
                ),
            ),
        )

        s = _EXPORTER.get_finished_spans()[0]
        assert s.attributes[GEN_AI_RESPONSE_TIME_TO_FIRST_CHUNK] == pytest.approx(0.35)

        # 只给 legacy 字段（老调用方）：仍然取得到，行为不倒退。
        _EXPORTER.clear()
        legacy_span = span_manager.create_agent_span()
        await handler.on_llm_start(
            span=legacy_span, inputs=None, instance_info={"class_name": "M"},
        )
        await handler.on_llm_end(
            span=legacy_span,
            outputs=AssistantMessage(
                content="x",
                usage_metadata=UsageMetadata(first_token_time="0.42"),
            ),
        )

        s_legacy = _EXPORTER.get_finished_spans()[0]
        assert s_legacy.attributes[GEN_AI_RESPONSE_TIME_TO_FIRST_CHUNK] == pytest.approx(0.42)

    @pytest.mark.parametrize("malformed", [["bad"], {"bad": 1}, "not-a-number"])
    async def test_llm_end_malformed_ttft_seconds_skips_attr_not_finalization(self, malformed):
        """非数值 `ttft_seconds`（raw-dict 调用方给的 list/dict/str）不设属性、不抛异常。

        `except (TypeError, ValueError)` 收窄回 `ValueError` 时，list/dict 会抛 TypeError 并
        打断 `on_llm_end`，`_set_end_attrs`/`_end_and_pop` 都不再执行，span 永远不结束。
        """
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()

        await handler.on_llm_start(
            span=agent_span, inputs=None, instance_info={"class_name": "M"},
        )
        raw = {
            "outputs": {
                "usage_metadata": {
                    "input_tokens": 1,
                    "output_tokens": 2,
                    "ttft_seconds": malformed,
                    # 显式字段优先：即使它畸形，也不拿 legacy 时刻值顶替。
                    "first_token_time": "9.99",
                }
            }
        }
        await handler.on_llm_end(span=agent_span, outputs=raw)

        s = _EXPORTER.get_finished_spans()[0]
        assert GEN_AI_RESPONSE_TIME_TO_FIRST_CHUNK not in s.attributes
        # 收尾照常：结束属性写下、span 关闭、manager 已摘除。
        assert OJ_END_TIME in s.attributes
        assert handler._span_manager.get(agent_span.invoke_id) is None

    async def test_embedding_start_sets_dimension_count(self):
        """EMBEDDING span: embeddings operation, GenAI "{operation} {model}"
        naming, request model and dimension count (core emitter:
        APIEmbedding._get_embeddings)."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        embedding_span = span_manager.create_agent_span()

        await handler.on_embedding_start(
            span=embedding_span,
            inputs={"text": "hello", "dimension": 768},
            instance_info={"class_name": "APIEmbedding", "model_name": "bge-m3"},
        )
        await handler.on_embedding_end(
            span=embedding_span,
            outputs={
                "vector_count": 1,
                "dimension": 768,
                "response_model": "bge-m3-20260101",
                "usage_input_tokens": 12,
            },
        )

        s = _EXPORTER.get_finished_spans()[0]
        assert s.name == "embeddings bge-m3"
        assert s.attributes[GEN_AI_OPERATION_NAME] == "embeddings"
        assert s.attributes[GEN_AI_REQUEST_MODEL] == "bge-m3"
        assert s.attributes[GEN_AI_RESPONSE_MODEL] == "bge-m3-20260101"
        assert s.attributes[GEN_AI_EMBEDDINGS_DIMENSION_COUNT] == 768
        assert s.attributes[GEN_AI_USAGE_INPUT_TOKENS] == 12
        assert s.attributes[GEN_AI_PROVIDER_NAME] == "openjiuwen"
        assert s.status.status_code == trace.StatusCode.OK

    async def test_embedding_error_marks_error(self):
        """on_embedding_error (fired by the core emitter on final failure)
        closes the span with ERROR status and error.type."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        embedding_span = span_manager.create_agent_span()

        await handler.on_embedding_start(
            span=embedding_span,
            inputs={"text": "hello"},
            instance_info={"class_name": "APIEmbedding", "model_name": "bge-m3"},
        )
        await handler.on_embedding_error(span=embedding_span, error=RuntimeError("boom"))

        s = _EXPORTER.get_finished_spans()[0]
        assert s.status.status_code == trace.StatusCode.ERROR
        assert s.attributes[ERROR_TYPE] == "RuntimeError"

    async def test_embedding_span_parents_onto_ambient_component_span(self):
        """End-to-end parenting: while a retrieval component span is open
        (context attached by on_call_start), an embedding span triggered from
        inside the component resolves the component span as its OTel parent
        instead of becoming an orphan root."""
        wf_handler = OtelWorkflowHandler(_OTEL_TRACER, OtelTracerConfig(redaction_enabled=False))
        agent_handler = OtelAgentHandler(_OTEL_TRACER, OtelTracerConfig(redaction_enabled=False))

        await wf_handler.on_call_start(
            invoke_id="kb_node",
            metadata={
                "component_id": "kb_node",
                "component_type": "KnowledgeRetrievalExecutable",
                "component_name": "kb_node",
                "workflow_id": "wf1",
                "top_k": 5,
                "data_source_ids": ["kb-a", "kb-b"],
            },
            inputs={"query": "q"},
            parent_node_id="",
        )

        # Simulate the core emitter firing inside component execution: the
        # ambient OTel context is whatever on_call_start attached (same task).
        agent_span = SpanManager("t").create_agent_span()
        await agent_handler.on_embedding_start(
            span=agent_span,
            inputs={"text": "q", "dimension": 1024},
            instance_info={"class_name": "APIEmbedding", "model_name": "bge-m3"},
        )
        await agent_handler.on_embedding_end(span=agent_span, outputs={"vector_count": 1})

        await wf_handler.on_call_done(invoke_id="kb_node", outputs={"results": ["d1"]})

        finished = _EXPORTER.get_finished_spans()
        by_name = {s.name: s for s in finished}
        comp = by_name["retrieval kb_node"]
        emb = by_name["embeddings bge-m3"]
        assert emb.parent is not None and emb.parent.span_id == comp.context.span_id
        assert emb.context.trace_id == comp.context.trace_id
        # Component-level metadata attrs exported via trace_metadata()
        assert comp.attributes[GEN_AI_RETRIEVAL_TOP_K] == 5
        assert list(comp.attributes[GEN_AI_DATA_SOURCE_ID]) == ["kb-a", "kb-b"]

    async def test_memory_start_sets_record_count(self):
        """MEMORY span entry point: record count from inputs."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        memory_span = span_manager.create_agent_span()

        await handler.on_memory_start(
            span=memory_span,
            inputs={"query": "q", "record_count": 12},
            instance_info={"class_name": "session-memory"},
        )
        await handler.on_memory_end(span=memory_span, outputs=None)

        s = _EXPORTER.get_finished_spans()[0]
        assert s.name == "memory.session-memory"
        assert s.attributes[GEN_AI_MEMORY_RECORD_COUNT] == 12

    async def test_workflow_invoke_error_sets_error_type(self):
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelWorkflowHandler(_OTEL_TRACER, config)

        await handler.on_call_start(
            invoke_id="wf_root",
            metadata={"workflow_id": "wf1"},
            parent_node_id="",
        )
        await handler.on_invoke(invoke_id="wf_root", exception=RuntimeError("wf failed"))

        s = _EXPORTER.get_finished_spans()[0]
        assert s.attributes[ERROR_TYPE] == "RuntimeError"




        s = _EXPORTER.get_finished_spans()[0]
        assert s.attributes[ERROR_TYPE] == "RuntimeError"




class TestOtelWorkflowHandlerDeferredEndNode:
    """Stream-consumer end nodes: span opens at the finalize marker, not the first chunk.

    Mix-mode end nodes fire on_call_start at the FIRST CHUNK (passive stream
    consumption), which made the end-node span appear before downstream batch
    nodes in the waterfall and inflated its duration by the whole streaming
    window. The begin event now carries metadata.defer_span_start for
    stream-path end nodes; the handler stashes it and opens the span at
    on_call_finalize (emitted when the stream is fully consumed). Fallback:
    if the marker never arrives, on_call_done materializes the span with the
    stashed first-chunk timestamp, reproducing the old [begin, done] window.
    """

    _END_METADATA = {
        "workflow_id": "wf1",
        "component_id": "end1",
        "component_name": "结束",
        "component_type": "End",
        "defer_span_start": True,
    }

    async def _start_deferred_end_node(self, handler):
        await handler.on_call_start(
            invoke_id="end1",
            metadata=dict(self._END_METADATA),
            parent_node_id="",
            session_id="workflow-session-123",
        )

    async def test_end_node_span_deferred_until_finalize_marker(self):
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelWorkflowHandler(_OTEL_TRACER, config)

        await self._start_deferred_end_node(handler)
        # No span yet: first chunk is passive consumption, not execution.
        assert "end1" in handler._deferred_end_starts
        assert handler._span_manager.get("end1") is None
        assert len(_EXPORTER.get_finished_spans()) == 0

        # Stream chunks during the deferral window are buffered, not dropped.
        await handler.on_pre_stream("end1", {"payload": "chunk-1"})
        await handler.on_pre_stream("end1", {"payload": "chunk-2"})
        assert len(handler._deferred_end_starts["end1"]["stream_inputs"]) == 2

        await handler.on_call_finalize("end1")
        assert "end1" not in handler._deferred_end_starts
        assert handler._span_manager.get("end1") is not None

        await handler.on_call_done("end1", outputs={"answer": "done"})

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        s = finished[0]
        assert s.name == "component.end1"
        # Buffered stream inputs replayed onto the materialized span.
        assert OJ_STREAM_INPUTS in s.attributes
        assert "chunk-1" in s.attributes[OJ_STREAM_INPUTS]
        assert "chunk-2" in s.attributes[OJ_STREAM_INPUTS]
        assert s.attributes[OJ_WORKFLOW_COMPONENT_ID] == "end1"
        assert s.attributes[OJ_SESSION_ID] == "workflow-session-123"

    async def test_end_node_fallback_opens_span_with_begin_timestamp(self):
        """Marker never arrived (stream error): on_call_done falls back to the
        old [first-chunk, done] window via the stashed begin timestamp."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelWorkflowHandler(_OTEL_TRACER, config)

        await self._start_deferred_end_node(handler)
        stash = handler._deferred_end_starts["end1"]
        begin_time = stash["begin_time"]

        await handler.on_pre_stream("end1", {"payload": "chunk-1"})
        # No on_call_finalize — straight to done (error path).
        await handler.on_call_done("end1", outputs=None)

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        s = finished[0]
        assert s.attributes[OJ_START_TIME] == str(begin_time)
        assert "chunk-1" in s.attributes[OJ_STREAM_INPUTS]
        assert "end1" not in handler._deferred_end_starts

    async def test_error_path_materializes_deferred_end_node_span(self):
        """End node failing before the finalize marker: on_invoke(exception)
        materializes the stashed span so the error marking has a target.

        On the error path core raises before both materializers (the finalize
        marker in stream_call and on_call_done in call), so on_invoke is the
        only remaining entry point — without it the end-node span disappears
        and the stash leaks.
        """
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelWorkflowHandler(_OTEL_TRACER, config)

        await self._start_deferred_end_node(handler)
        stash = handler._deferred_end_starts["end1"]
        begin_time = stash["begin_time"]
        await handler.on_pre_stream("end1", {"payload": "chunk-1"})

        await handler.on_invoke(invoke_id="end1", exception=RuntimeError("end node failed"))

        assert "end1" not in handler._deferred_end_starts
        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        s = finished[0]
        # Name policy differs across release lines (human-readable component
        # name vs component id); pin the stable component-id attribute.
        assert s.name.startswith("component.")
        assert s.attributes[OJ_WORKFLOW_COMPONENT_ID] == "end1"
        assert s.attributes[ERROR_TYPE] == "RuntimeError"
        assert s.attributes[OJ_STATUS] == NodeStatus.ERROR.value
        assert s.attributes[OJ_START_TIME] == str(begin_time)
        # Buffered stream chunks replayed onto the materialized span.
        assert "chunk-1" in s.attributes[OJ_STREAM_INPUTS]

    async def test_interrupt_path_materializes_deferred_end_node_span(self):
        """GraphInterrupt on a deferred end node: span materializes and is
        marked interrupted (control-flow signal, no OTel error status), stash
        popped."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelWorkflowHandler(_OTEL_TRACER, config)

        await self._start_deferred_end_node(handler)
        await handler.on_pre_stream("end1", {"payload": "chunk-1"})

        await handler.on_invoke(
            invoke_id="end1",
            exception=GraphInterrupt(Interrupt({"wait_for": "user_input"})),
        )

        assert "end1" not in handler._deferred_end_starts
        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        s = finished[0]
        assert s.name.startswith("component.")
        assert s.attributes[OJ_WORKFLOW_COMPONENT_ID] == "end1"
        assert s.attributes[OJ_STATUS] == NodeStatus.INTERRUPTED.value
        assert ERROR_TYPE not in s.attributes

    async def test_deferred_window_batch_payload_replayed(self):
        """Batch-invoke events inside the deferral window must not be dropped.

        Mix-mode end nodes fire on_pre_invoke / on_post_invoke while the span
        is still stashed (the stream begin won the single-fire guard).
        on_post_invoke is the only source of the end node's final outputs,
        so both payloads are buffered and replayed at materialization.
        """
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelWorkflowHandler(_OTEL_TRACER, config)

        await self._start_deferred_end_node(handler)
        # Batch-side events inside the window (stream begin won the guard).
        await handler.on_pre_invoke(
            "end1",
            inputs={"question": "q1"},
            component_metadata={"component_id": "end1", "component_name": "结束"},
        )
        await handler.on_pre_stream("end1", {"payload": "chunk-1"})
        await handler.on_post_invoke("end1", outputs={"answer": "final-answer"})
        assert handler._deferred_end_starts["end1"]["inputs"] == {"question": "q1"}
        assert handler._deferred_end_starts["end1"]["outputs"] == {"answer": "final-answer"}

        await handler.on_call_finalize("end1")
        await handler.on_call_done("end1", outputs=None)

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        s = finished[0]
        assert "q1" in s.attributes[OJ_WORKFLOW_INPUTS]
        assert "final-answer" in s.attributes[OJ_WORKFLOW_OUTPUTS]
        assert "chunk-1" in s.attributes[OJ_STREAM_INPUTS]
        assert s.attributes[OJ_WORKFLOW_COMPONENT_NAME] == "结束"

    async def test_deferred_window_payload_survives_error_path(self):
        """Payload buffered in the deferral window also lands on the error
        span materialized by on_invoke(exception), matching the
        pre-deferral behavior where the span already carried it."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelWorkflowHandler(_OTEL_TRACER, config)

        await self._start_deferred_end_node(handler)
        await handler.on_pre_invoke(
            "end1",
            inputs={"question": "q1"},
            component_metadata={"component_id": "end1", "component_name": "结束"},
        )
        await handler.on_post_invoke("end1", outputs={"answer": "partial-answer"})

        await handler.on_invoke(invoke_id="end1", exception=RuntimeError("boom"))

        assert "end1" not in handler._deferred_end_starts
        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        s = finished[0]
        assert "q1" in s.attributes[OJ_WORKFLOW_INPUTS]
        assert "partial-answer" in s.attributes[OJ_WORKFLOW_OUTPUTS]
        assert s.attributes[ERROR_TYPE] == "RuntimeError"
        assert s.attributes[OJ_STATUS] == NodeStatus.ERROR.value

    async def test_finalize_marker_without_stash_is_ignored(self):
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelWorkflowHandler(_OTEL_TRACER, config)

        await handler.on_call_finalize("unknown-end")
        assert handler._span_manager.get("unknown-end") is None
        assert len(_EXPORTER.get_finished_spans()) == 0

    async def test_regular_component_untouched_by_deferral(self):
        """Components without defer_span_start keep the immediate-span path."""
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelWorkflowHandler(_OTEL_TRACER, config)

        await handler.on_call_start(
            invoke_id="llm1",
            metadata={
                "workflow_id": "wf1",
                "component_id": "llm1",
                "component_name": "大模型",
                "component_type": "LLM",
            },
            parent_node_id="",
        )
        assert handler._span_manager.get("llm1") is not None
        assert handler._deferred_end_starts == {}


class TestSpanTimestampsUseBusinessClock:
    """OTel span start/end timestamps must carry the agent span's business
    times, not the event-processing wall clock. Field reports showed every
    span with a zero duration while openjiuwen.elapsedTime was correct:
    start_span/end() were both stamped at processing time when events
    flushed together."""

    async def test_llm_span_duration_uses_business_times(self):
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()
        start_dt = datetime.now() - timedelta(seconds=10)
        end_dt = datetime.now() - timedelta(seconds=2)
        span_manager.update_span(agent_span, {"start_time": start_dt})
        span_manager.update_span(agent_span, {"end_time": end_dt})

        await handler.on_llm_start(
            span=agent_span,
            inputs={"prompt": "hello"},
            instance_info={"class_name": "TestModel"},
        )
        await handler.on_llm_end(span=agent_span, outputs={"response": "world"})

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        s = finished[0]
        assert s.start_time == int(start_dt.timestamp() * 1e9)
        assert s.end_time == int(end_dt.timestamp() * 1e9)
        # Real 8s duration, not the microseconds between the two handler calls
        assert s.end_time - s.start_time >= 7 * 10**9

    async def test_error_span_end_uses_business_end_time(self):
        config = OtelTracerConfig(redaction_enabled=False)
        handler = OtelAgentHandler(_OTEL_TRACER, config)

        span_manager = SpanManager("test-trace-id")
        agent_span = span_manager.create_agent_span()
        start_dt = datetime.now() - timedelta(seconds=30)
        end_dt = datetime.now() - timedelta(seconds=1)
        span_manager.update_span(agent_span, {"start_time": start_dt})
        span_manager.update_span(agent_span, {"end_time": end_dt})

        await handler.on_llm_start(
            span=agent_span,
            inputs={"prompt": "hello"},
            instance_info={"class_name": "TestModel"},
        )
        await handler.on_llm_error(span=agent_span, error=ValueError("boom"))

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) == 1
        s = finished[0]
        assert s.status.status_code == trace.StatusCode.ERROR
        assert s.start_time == int(start_dt.timestamp() * 1e9)
        assert s.end_time == int(end_dt.timestamp() * 1e9)
