# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
"""Payload release on span end.

Spans live in ``SpanManager._session_spans`` for the whole session (the
parent/child bookkeeping and ``last_span`` depend on them), so finished spans
must drop their payload explicitly. These tests pin that behaviour.
"""

import pytest

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.session.stream.emitter import StreamEmitter
from openjiuwen.core.session.stream.manager import StreamWriterManager
from openjiuwen.core.session.tracer.handler import TraceAgentHandler, TraceWorkflowHandler
from openjiuwen.core.session.tracer.span import SpanManager, TraceAgentSpan

pytestmark = pytest.mark.asyncio

BIG = "payload-" * 4096


class _Recorder:
    def __init__(self):
        self.chunks = []

    async def write(self, data):
        self.chunks.append(data)


class _WriterManager:
    def __init__(self, writer):
        self._writer = writer

    def get_trace_writer(self):
        return self._writer


def _agent_handler():
    writer = _Recorder()
    manager = SpanManager("trace", session_id="session")
    return TraceAgentHandler(_WriterManager(writer), manager), manager, writer


def _workflow_handler():
    writer = _Recorder()
    manager = SpanManager("trace", parent_node_id="", session_id="session")
    return TraceWorkflowHandler(_WriterManager(writer), manager), manager, writer


async def _open_agent_span(handler, manager, invoke_type="llm", class_name="Model"):
    span = manager.create_agent_span()
    await getattr(handler, f"on_{invoke_type}_start")(
        span=span,
        inputs={"prompt": BIG},
        instance_info={"class_name": class_name, "tools": [BIG], "type": invoke_type},
    )
    if invoke_type == "llm":
        await handler.on_llm_request(span=span, llm_params={"messages": BIG})
    else:
        span.on_invoke_data = [{"llm_params": {"messages": BIG}}]
        manager.update_span(span, {})
    return span


class TestAgentSpanRelease:

    @pytest.mark.parametrize("invoke_type", ["llm", "plugin", "chain", "prompt", "retriever", "evaluator", "workflow"])
    async def test_end_drops_payload_but_keeps_record(self, invoke_type):
        handler, manager, writer = _agent_handler()
        span = await _open_agent_span(handler, manager, invoke_type)
        await getattr(handler, f"on_{invoke_type}_end")(span=span, outputs={"answer": BIG})

        assert writer.chunks, "the final trace frame must still be emitted"
        held = manager.get_span(span.invoke_id)
        assert held is span, "the span record must stay for parent/child bookkeeping"
        assert held.inputs is None
        assert held.outputs is None
        assert held.on_invoke_data is None
        assert held.invoke_type == invoke_type
        assert held.name == "Model"

    @pytest.mark.parametrize("invoke_type", ["llm", "plugin", "chain", "prompt", "retriever", "evaluator", "workflow"])
    async def test_error_drops_payload(self, invoke_type):
        handler, manager, _ = _agent_handler()
        span = await _open_agent_span(handler, manager, invoke_type)
        await getattr(handler, f"on_{invoke_type}_error")(span=span, error=RuntimeError("boom"))

        held = manager.get_span(span.invoke_id)
        assert held.inputs is None
        assert held.outputs is None
        assert held.on_invoke_data is None

    async def test_meta_data_keeps_identity_only(self):
        handler, manager, _ = _agent_handler()
        span = await _open_agent_span(handler, manager)
        await handler.on_llm_end(span=span, outputs={"answer": BIG})

        assert span.meta_data == {"class_name": "Model", "type": "llm"}

    async def test_emitted_frame_still_carries_the_payload(self):
        handler, manager, writer = _agent_handler()
        span = await _open_agent_span(handler, manager)
        await handler.on_llm_end(span=span, outputs={"answer": BIG})

        payload = writer.chunks[-1].payload if hasattr(writer.chunks[-1], "payload") else writer.chunks[-1]["payload"]
        assert payload["inputs"]["prompt"] == BIG
        assert payload["outputs"]["answer"] == BIG

    async def test_end_span_is_idempotent_and_ignores_unknown_ids(self):
        handler, manager, _ = _agent_handler()
        span = await _open_agent_span(handler, manager)
        await handler.on_llm_end(span=span, outputs={"answer": BIG})

        manager.end_span(span.invoke_id)
        manager.end_span(span.invoke_id)
        manager.end_span("does-not-exist")
        assert span.inputs is None

    async def test_last_span_still_resolves_after_release(self):
        handler, manager, _ = _agent_handler()
        span = await _open_agent_span(handler, manager)
        await handler.on_llm_end(span=span, outputs={"answer": BIG})

        assert manager.last_span is span
        child = manager.create_agent_span(manager.last_span)
        assert child.parent_invoke_id == span.invoke_id
        assert span.child_invokes_id == [child.invoke_id]


class TestWorkflowSpanRelease:

    async def test_component_error_drops_payload_without_call_done(self):
        # trace_error() reports a component failure through on_invoke(exception=...)
        # and on_call_done never follows, so this event is the terminal one.
        # Vertex wraps component failures in BaseError before tracing them.
        error = BaseError(StatusCode.WORKFLOW_EXECUTION_ERROR, reason="boom", workflow="wf")
        handler, manager, writer = _workflow_handler()
        await handler.on_call_start("node", metadata={"component_type": "LLM"}, inputs={"query": BIG})
        for _ in range(4):
            await handler.on_post_stream("node", chunk={"delta": BIG})
        await handler.on_invoke("node", exception=error)

        held = manager.get_span("node")
        # on_call_start without need_send emits nothing; the error frame is
        # the only one and must still carry the payload.
        assert len(writer.chunks) == 1
        last = writer.chunks[-1]
        payload = last.payload if hasattr(last, "payload") else last["payload"]
        assert payload["inputs"] == {"query": BIG}
        assert payload["error"]["error_code"] == StatusCode.WORKFLOW_EXECUTION_ERROR.code
        assert held is not None
        assert held.inputs is None
        assert held.outputs is None
        assert held.stream_outputs is None
        assert held.on_invoke_data is None

    async def test_late_error_after_release_does_not_crash(self):
        handler, manager, _ = _workflow_handler()
        await handler.on_call_start("node", metadata={"component_type": "LLM"}, inputs={"query": BIG})
        await handler.on_invoke("node", on_invoke_data={"step": 1})
        await handler.on_call_done("node")
        assert manager.get_span("node").on_invoke_data is None

        await handler.on_invoke("node", on_invoke_data={"inner_error": {"reason": "late"}})
        assert manager.get_span("node").on_invoke_data == [{"inner_error": {"reason": "late"}}]

    async def test_interrupt_keeps_payload_for_resume(self):
        from openjiuwen.core.graph.pregel import GraphInterrupt

        handler, manager, _ = _workflow_handler()
        await handler.on_call_start("node", metadata={"component_type": "LLM"}, inputs={"query": BIG})
        await handler.on_invoke("node", exception=GraphInterrupt("pause"))

        held = manager.get_span("node")
        assert held.inputs == {"query": BIG}
        assert held.status == "interrupted"

    async def test_call_done_drops_payload_and_emits(self):

        handler, manager, writer = _workflow_handler()
        await handler.on_call_start("node", metadata={"component_type": "LLM"}, inputs={"query": BIG})
        for _ in range(8):
            await handler.on_post_stream("node", chunk={"delta": BIG})
        await handler.on_invoke("node", on_invoke_data={"llm_params": {"messages": BIG}})
        await handler.on_post_invoke("node", outputs=BIG)
        await handler.on_call_done("node", outputs=BIG)

        held = manager.get_span("node")
        assert writer.chunks, "the final trace frame must still be emitted"
        assert held.inputs is None
        assert held.outputs is None
        assert held.stream_inputs is None
        assert held.stream_outputs is None
        assert held.on_invoke_data is None
        assert not hasattr(held, "meta_data")

    async def test_cancel_drops_payload_without_extra_frame(self):
        handler, manager, writer = _workflow_handler()
        await handler.on_call_start("node", metadata={"component_type": "LLM"}, inputs={"query": BIG})
        await handler.on_post_stream("node", chunk={"delta": BIG})
        emitted_before = len(writer.chunks)

        await handler.on_call_cancel("node", workflow_id="wf", session_id="session")

        assert len(writer.chunks) == emitted_before, "cancel must not synthesise a trace frame"
        held = manager.get_span("node")
        assert held is not None
        assert held.inputs is None
        assert held.stream_outputs is None

    async def test_cancel_for_unknown_invoke_is_a_noop(self):
        handler, manager, writer = _workflow_handler()
        await handler.on_call_cancel("nope", workflow_id="wf", session_id="session")
        assert writer.chunks == []
        assert manager.get_span("nope") is None


class TestNoCrashAfterRelease:

    async def test_late_events_after_release_do_not_raise(self):
        handler, manager, _ = _workflow_handler()
        await handler.on_call_start("node", metadata={"component_type": "End"}, inputs={"query": BIG})
        await handler.on_post_invoke("node", outputs=BIG)
        await handler.on_call_done("node")

        await handler.on_post_invoke("node", outputs={"late": True})
        await handler.on_post_stream("node", chunk={"delta": "x"})
        await handler.on_interact("node", inputs={"user": "hi"}, component_metadata={})

        held = manager.get_span("node")
        assert held is not None
        assert held.component_type == "End"

    async def test_tracer_routing_reaches_builtin_handlers(self):
        from openjiuwen.core.session.tracer.tracer import Tracer

        writer = _Recorder()
        tracer = Tracer(session_id="session")
        tracer.init(StreamWriterManager(StreamEmitter()))
        tracer._agent_handlers["tracer_agent"]._stream_writer = writer
        span = tracer.tracer_agent_span_manager.create_agent_span()

        await tracer.trigger(
            "tracer_agent", "on_llm_start", span=span,
            inputs={"prompt": BIG}, instance_info={"class_name": "Model"},
        )
        await tracer.trigger("tracer_agent", "on_llm_end", span=span, outputs={"answer": BIG})

        assert writer.chunks
        assert tracer.tracer_agent_span_manager.get_span(span.invoke_id).inputs is None
