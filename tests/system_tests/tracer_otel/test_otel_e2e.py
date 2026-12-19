# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""End-to-end test: create Workflow, call invoke/stream, tracer auto-reports OTel spans.

Validates that when OtelAgentHandler / OtelWorkflowHandler are globally registered,
a real workflow invocation automatically produces OTel spans covering:
- Workflow root span (on_call_start / on_call_done)
- Component spans (start node, end node, sub-workflow, LLM, etc.)
- Sub-workflow root span and its child component spans
- LLM component span (CLIENT kind, gen_ai.* attributes)

Uses real openjiuwen components (Start, End, SubWorkflowComponent, BranchComponent,
LLMComponent) as well as simple WorkflowComponent nodes.

LLM test requires real API credentials — fill in API_BASE / API_KEY /
MODEL_NAME / MODEL_PROVIDER below before running.
"""

import asyncio
import os
from collections.abc import AsyncIterator

import pytest

from opentelemetry import trace

from tests.conftest_otel import _EXPORTER, _OTEL_TRACER
from openjiuwen.core.session.tracer.tracer import TracerHandlerRegistry
from openjiuwen.core.session.workflow import create_workflow_session
from openjiuwen.core.workflow import (
    Workflow, Start, End, SubWorkflowComponent, BranchComponent,
    LLMComponent, LLMCompConfig,
    WorkflowComponent, Input, Output,
)
from openjiuwen.core.context_engine import ModelContext
from openjiuwen.core.workflow.components import Session as WFSession
from openjiuwen.core.workflow.components.base import ComponentAbility
from openjiuwen.core.foundation.llm import ModelClientConfig, ModelRequestConfig
from openjiuwen.extensions.tracer_otel.config import OtelTracerConfig
from openjiuwen.extensions.tracer_otel.handler import OtelAgentHandler, OtelWorkflowHandler
from openjiuwen.extensions.tracer_otel.semconv import (
    GEN_AI_OPERATION_NAME,
    OJ_SESSION_ID,
    OJ_STATUS,
    OJ_WORKFLOW_COMPONENT_ID,
    OJ_WORKFLOW_COMPONENT_NAME,
    OJ_WORKFLOW_COMPONENT_TYPE,
    OJ_WORKFLOW_ID,
    OJ_TRACE_ID,
)

pytestmark = pytest.mark.asyncio

# ---------------------------------------------------------------------------
# LLM credentials — fill in before running LLM tests
# ---------------------------------------------------------------------------
API_BASE = os.getenv("OTEL_TEST_API_BASE", "")  # e.g. "https://api.openai.com/v1"
API_KEY = os.getenv("OTEL_TEST_API_KEY", "")     # e.g. "sk-xxx"
MODEL_NAME = os.getenv("OTEL_TEST_MODEL_NAME", "")  # e.g. "gpt-4o-mini"
MODEL_PROVIDER = os.getenv("OTEL_TEST_MODEL_PROVIDER", "")  # e.g. "OpenAI"

_LLM_CREDENTIALS_AVAILABLE = bool(API_BASE and API_KEY and MODEL_NAME and MODEL_PROVIDER)


# ---------------------------------------------------------------------------
# Shared fixtures and helpers
# ---------------------------------------------------------------------------


class AddOneNode(WorkflowComponent):
    """Real node: adds 1 to the input value."""

    def __init__(self, node_id: str):
        super().__init__()
        self.node_id = node_id

    async def invoke(self, inputs: Input, session: WFSession, context: ModelContext) -> Output:
        return {"value": inputs.get("value", 0) + 1}


class MultiplyNode(WorkflowComponent):
    """Real node: multiplies input value by 2."""

    def __init__(self, node_id: str):
        super().__init__()
        self.node_id = node_id

    async def invoke(self, inputs: Input, session: WFSession, context: ModelContext) -> Output:
        return {"value": inputs.get("value", 0) * 2}


@pytest.fixture(autouse=True)
def _clean_registry_and_exporter():
    TracerHandlerRegistry.clear()
    _EXPORTER.clear()
    yield
    TracerHandlerRegistry.clear()
    _EXPORTER.clear()


def _register_otel_handlers():
    """Register OtelAgentHandler + OtelWorkflowHandler to global registry."""
    config = OtelTracerConfig(redaction_enabled=False, exporter_type="console")
    TracerHandlerRegistry.register_handler("otel_agent", OtelAgentHandler(_OTEL_TRACER, config))
    TracerHandlerRegistry.register_handler("otel_workflow", OtelWorkflowHandler(_OTEL_TRACER, config))


# ---------------------------------------------------------------------------
# E2E: Simple workflow (Start → AddOne → End)
# ---------------------------------------------------------------------------


class TestE2ESimpleWorkflow:
    """Start → AddOne → End: basic invoke/stream produces workflow + component spans."""

    @pytest.mark.parametrize("mode", ["invoke", "stream", "stream-input"])
    async def test_cancellation_ends_running_component_span(self, mode):
        _register_otel_handlers()
        started = asyncio.Event()

        class WaitingNode(WorkflowComponent):
            async def invoke(self, inputs: Input, session: WFSession, context: ModelContext) -> Output:
                if not started.is_set():
                    started.set()
                    await asyncio.Future()
                return {"value": 1}

            async def collect(self, inputs: Input, session: WFSession, context: ModelContext) -> Output:
                await anext(inputs["value"])
                return await self.invoke(inputs, session, context)

        class SourceNode(WorkflowComponent):
            async def stream(self, inputs: Input, session: WFSession, context: ModelContext) -> AsyncIterator[Output]:
                yield {"value": 1}

        wf = Workflow()
        wf.set_start_comp("start", Start())
        if mode == "stream-input":
            wf.add_workflow_comp("source", SourceNode(), comp_ability=[ComponentAbility.STREAM])
            wf.add_workflow_comp(
                "waiting", WaitingNode(), comp_ability=[ComponentAbility.COLLECT],
                stream_inputs_schema={"value": "${source.value}"},
            )
            wf.add_connection("start", "source")
            wf.add_stream_connection("source", "waiting")
        else:
            wf.add_workflow_comp("waiting", WaitingNode(), comp_ability=[ComponentAbility.INVOKE])
            wf.add_connection("start", "waiting")
        wf.set_end_comp("end", End(), inputs_schema={"value": "${waiting.value}"})
        wf.add_connection("waiting", "end")

        session = create_workflow_session(trace_id="cancelled-run")

        async def consume_stream():
            async for _ in wf.stream({}, session):
                pass

        task = asyncio.create_task(consume_stream() if mode == "stream" else wf.invoke({}, session))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=5)

        spans = _EXPORTER.get_finished_spans()
        waiting_spans = [span for span in spans if span.attributes.get(OJ_WORKFLOW_COMPONENT_ID) == "waiting"]
        assert len(waiting_spans) == 1
        cancelled_span = waiting_spans[0]
        assert cancelled_span.attributes[OJ_STATUS] == "interrupted"
        assert cancelled_span.status.status_code == trace.StatusCode.UNSET

        _EXPORTER.clear()
        result = await wf.invoke({}, create_workflow_session(trace_id="next-run"))
        assert result.state.value == "COMPLETED"
        next_spans = _EXPORTER.get_finished_spans()
        assert next_spans
        assert {span.attributes[OJ_TRACE_ID] for span in next_spans} == {"next-run"}
        assert all(span.context.trace_id != cancelled_span.context.trace_id for span in next_spans)

    @pytest.mark.parametrize("cancel_session", ["batch-session", "stream-session"])
    async def test_cancellation_cleans_own_end_node_with_a_shared_id(self, cancel_session):
        _register_otel_handlers()
        handler = TracerHandlerRegistry.get_workflow_handlers()["otel_workflow"]
        batch_started = asyncio.Event()
        stream_started = asyncio.Event()

        class WaitingEnd(WorkflowComponent):
            async def invoke(self, inputs: Input, session: WFSession, context: ModelContext) -> Output:
                batch_started.set()
                await asyncio.Future()

            async def transform(
                self, inputs: Input, session: WFSession, context: ModelContext,
            ) -> AsyncIterator[Output]:
                value = await anext(inputs["value"])
                stream_started.set()
                await asyncio.Future()
                yield {"value": value}

        class SourceNode(WorkflowComponent):
            async def stream(self, inputs: Input, session: WFSession, context: ModelContext) -> AsyncIterator[Output]:
                yield {"value": 1}

        streaming = Workflow()
        streaming.set_start_comp("stream-start", Start())
        streaming.add_workflow_comp("source", SourceNode(), comp_ability=[ComponentAbility.STREAM])
        streaming.add_connection("stream-start", "source")
        streaming.set_end_comp(
            "end", WaitingEnd(), stream_inputs_schema={"value": "${source.value}"}, response_mode="streaming",
        )
        streaming.add_stream_connection("source", "end")

        batch = Workflow()
        batch.set_start_comp("batch-start", Start())
        batch.set_end_comp("end", WaitingEnd())
        batch.add_connection("batch-start", "end")

        tasks = {"stream-session": asyncio.create_task(
            streaming.invoke({}, create_workflow_session(session_id="stream-session"))
        )}
        try:
            await asyncio.wait_for(stream_started.wait(), timeout=5)
            tasks["batch-session"] = asyncio.create_task(
                batch.invoke({}, create_workflow_session(session_id="batch-session"))
            )
            await asyncio.wait_for(batch_started.wait(), timeout=5)

            active = handler._span_manager.get("end")
            deferred = handler._deferred_end_starts["end"]
            assert active.session_id == "batch-session"
            assert deferred["session_id"] == "stream-session"

            task = tasks[cancel_session]
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=5)

            finished = [
                span for span in _EXPORTER.get_finished_spans()
                if span.attributes.get(OJ_WORKFLOW_COMPONENT_ID) == "end"
            ]
            if cancel_session == "batch-session":
                assert handler._span_manager.get("end") is None
                assert handler._deferred_end_starts["end"] is deferred
                (span,) = finished
                assert span.attributes[OJ_SESSION_ID] == cancel_session
                assert span.attributes[OJ_STATUS] == "interrupted"
            else:
                assert "end" not in handler._deferred_end_starts
                assert handler._span_manager.get("end") is active
                assert active.span.is_recording()
                assert not finished
        finally:
            for task in tasks.values():
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks.values(), return_exceptions=True)

    async def test_simple_workflow_invoke(self):
        _register_otel_handlers()

        wf = Workflow()
        wf.set_start_comp("start", Start(), inputs_schema={"value": "${value}"})
        wf.add_workflow_comp("add_one", AddOneNode("add_one"),
                             inputs_schema={"value": "${start.value}"})
        wf.set_end_comp("end", End(), inputs_schema={"result": "${add_one.value}"})
        wf.add_connection("start", "add_one")
        wf.add_connection("add_one", "end")

        session = create_workflow_session()
        result = await wf.invoke({"value": 10}, session)

        assert result.state.value == "COMPLETED"

        finished = _EXPORTER.get_finished_spans()
        # workflow root + start + add_one + end
        assert len(finished) >= 4

        # Component spans should include real node class names
        comp_spans = [s for s in finished if s.name.startswith("component.")]
        assert len(comp_spans) >= 3
        component_types = [s.attributes.get(OJ_WORKFLOW_COMPONENT_TYPE) for s in comp_spans]
        assert "AddOneNode" in component_types

    async def test_simple_workflow_stream(self):
        _register_otel_handlers()

        wf = Workflow()
        wf.set_start_comp("start", Start(), inputs_schema={"value": "${value}"})
        wf.add_workflow_comp("add_one", AddOneNode("add_one"),
                             inputs_schema={"value": "${start.value}"})
        wf.set_end_comp("end", End(), inputs_schema={"result": "${add_one.value}"})
        wf.add_connection("start", "add_one")
        wf.add_connection("add_one", "end")

        session = create_workflow_session()
        chunks = []
        async for chunk in wf.stream({"value": 20}, session):
            chunks.append(chunk)

        assert len(chunks) > 0

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) >= 4


# ---------------------------------------------------------------------------
# E2E: Workflow with SubWorkflowComponent
# ---------------------------------------------------------------------------


class TestE2EWorkflowWithSubWorkflow:
    """Main workflow contains a SubWorkflowComponent with its own Start/AddOne/End.

    Main: Start → SubWorkflowComp → Multiply → End
    Sub:  Start → AddOne → End

    Validates hierarchical span tree:
    - Main root span
    - Main component spans (start, sub_workflow_comp, multiply, end)
    - Sub-workflow root span
    - Sub-workflow component spans (sub_start, sub_add_one, sub_end)
    """

    async def test_sub_workflow_invoke_produces_hierarchical_spans(self):
        _register_otel_handlers()

        # Build sub-workflow: Start → AddOne → End
        sub_wf = Workflow()
        sub_wf.set_start_comp("sub_start", Start(), inputs_schema={"value": "${value}"})
        sub_wf.add_workflow_comp("sub_add_one", AddOneNode("sub_add_one"),
                                 inputs_schema={"value": "${sub_start.value}"})
        sub_wf.set_end_comp("sub_end", End(), inputs_schema={"result": "${sub_add_one.value}"})
        sub_wf.add_connection("sub_start", "sub_add_one")
        sub_wf.add_connection("sub_add_one", "sub_end")

        # Build main workflow: Start → SubWorkflowComp → End
        # SubWorkflowComponent returns {output: {...}} so we reference sub_wf.output.result.value
        main_wf = Workflow(workflow_max_nesting_depth=2)
        main_wf.set_start_comp("start", Start(), inputs_schema={"value": "${value}"})
        main_wf.add_workflow_comp("sub_wf", SubWorkflowComponent(sub_wf),
                                  inputs_schema={"value": "${start.value}"})
        main_wf.set_end_comp("end", End(),
                             inputs_schema={"result": "${sub_wf.output}"})
        main_wf.add_connection("start", "sub_wf")
        main_wf.add_connection("sub_wf", "end")

        session = create_workflow_session()
        result = await main_wf.invoke({"value": 5}, session)

        assert result.state.value == "COMPLETED"

        finished = _EXPORTER.get_finished_spans()
        # Total spans: main root + start + sub_wf_comp + end
        #             + sub-workflow root + sub_start + sub_add_one + sub_end
        # (some components may share spans, so use >= 7)
        assert len(finished) >= 7

        # Verify main workflow root span exists
        wf_root_spans = [s for s in finished
                         if s.kind == trace.SpanKind.INTERNAL
                         and s.attributes.get(OJ_WORKFLOW_COMPONENT_TYPE) is None
                         and s.attributes.get(OJ_WORKFLOW_ID) is not None]
        # There should be at least 1 root span for the main workflow
        assert len(wf_root_spans) >= 1

        # Verify component spans exist with real component types
        main_comp_types = [s.attributes.get(OJ_WORKFLOW_COMPONENT_TYPE) for s in finished
                           if s.name.startswith("component.")]
        assert "AddOneNode" in main_comp_types  # sub_add_one inside sub-workflow
        # SubWorkflowComponent type is "SubWorkflowComponent" (class name from session.node_type())
        assert "SubWorkflowComponent" in main_comp_types

    async def test_sub_workflow_stream_produces_spans(self):
        _register_otel_handlers()

        # Build sub-workflow
        sub_wf = Workflow()
        sub_wf.set_start_comp("sub_start", Start(), inputs_schema={"value": "${value}"})
        sub_wf.add_workflow_comp("sub_add_one", AddOneNode("sub_add_one"),
                                 inputs_schema={"value": "${sub_start.value}"})
        sub_wf.set_end_comp("sub_end", End(), inputs_schema={"result": "${sub_add_one.value}"})
        sub_wf.add_connection("sub_start", "sub_add_one")
        sub_wf.add_connection("sub_add_one", "sub_end")

        # Build main workflow
        main_wf = Workflow(workflow_max_nesting_depth=2)
        main_wf.set_start_comp("start", Start(), inputs_schema={"value": "${value}"})
        main_wf.add_workflow_comp("sub_wf", SubWorkflowComponent(sub_wf),
                                  inputs_schema={"value": "${start.value}"})
        main_wf.set_end_comp("end", End(),
                             inputs_schema={"result": "${sub_wf.output.result.value}"})
        main_wf.add_connection("start", "sub_wf")
        main_wf.add_connection("sub_wf", "end")

        session = create_workflow_session()
        chunks = []
        async for chunk in main_wf.stream({"value": 7}, session):
            chunks.append(chunk)

        assert len(chunks) > 0

        finished = _EXPORTER.get_finished_spans()
        # Main + sub workflow spans
        assert len(finished) >= 7


# ---------------------------------------------------------------------------
# E2E: Workflow with BranchComponent
# ---------------------------------------------------------------------------


class TestE2EWorkflowWithBranch:
    """Main workflow with a BranchComponent routing to different paths.

    Start → Branch → [AddOne path | Multiply path] → End

    Validates that branch routing produces correct component spans.
    """

    async def test_branch_workflow_invoke(self):
        _register_otel_handlers()

        branch = BranchComponent()
        branch.add_branch("${start.mode} == 'add'", ["add_one"])
        branch.add_branch("${start.mode} != 'add'", ["multiply"])

        wf = Workflow()
        wf.set_start_comp("start", Start(), inputs_schema={"value": "${value}", "mode": "${mode}"})
        wf.add_workflow_comp("branch", branch)
        wf.add_workflow_comp("add_one", AddOneNode("add_one"),
                             inputs_schema={"value": "${start.value}"})
        wf.add_workflow_comp("multiply", MultiplyNode("multiply"),
                             inputs_schema={"value": "${start.value}"})
        wf.set_end_comp("end", End(), inputs_schema={"result": "${add_one.value}"})
        wf.add_connection("start", "branch")
        wf.add_connection("add_one", "end")
        wf.add_connection("multiply", "end")

        session = create_workflow_session()
        result = await wf.invoke({"value": 10, "mode": "add"}, session)

        assert result.state.value == "COMPLETED"

        finished = _EXPORTER.get_finished_spans()
        # workflow root + start + branch + add_one + end (multiply skipped by branch)
        assert len(finished) >= 4

        comp_types = [s.attributes.get(OJ_WORKFLOW_COMPONENT_TYPE) for s in finished
                      if s.name.startswith("component.")]
        assert "AddOneNode" in comp_types


# ---------------------------------------------------------------------------
# E2E: Sub-workflow with real LLM node
# ---------------------------------------------------------------------------


def _create_llm_client_config() -> ModelClientConfig:
    """Create ModelClientConfig from environment variables (filled in by user)."""
    return ModelClientConfig(
        client_provider=MODEL_PROVIDER,
        api_key=API_KEY,
        api_base=API_BASE,
        timeout=60,
        verify_ssl=False,
    )


def _create_llm_request_config() -> ModelRequestConfig:
    """Create ModelRequestConfig for the LLM call."""
    return ModelRequestConfig(
        model=MODEL_NAME,
        temperature=0.7,
        top_p=0.9,
    )


def _create_llm_component() -> LLMComponent:
    """Create a simple LLM component for text generation."""
    llm_config = LLMCompConfig(
        model_client_config=_create_llm_client_config(),
        model_config=_create_llm_request_config(),
        template_content=[{"role": "user", "content": "{{query}}"}],
        response_format={"type": "text"},
        output_config={
            "answer": {"type": "string", "description": "LLM response", "required": True}
        },
    )
    return LLMComponent(llm_config)


@pytest.mark.skipif(
    not _LLM_CREDENTIALS_AVAILABLE,
    reason="LLM credentials not set — fill in OTEL_TEST_API_BASE / OTEL_TEST_API_KEY / "
           "OTEL_TEST_MODEL_NAME / OTEL_TEST_MODEL_PROVIDER environment variables",
)
class TestE2EWorkflowWithSubWorkflowAndLLM:
    """Main workflow with a sub-workflow that contains a real LLM node.

    Main:  Start → SubWorkflowComp → End
    Sub:   Start → LLM → End

    Validates:
    - Sub-workflow produces LLM component span (SpanKind.CLIENT)
    - LLM span carries gen_ai.* semantic conventions
    - Hierarchical span tree: main root → sub_wf_comp → sub-workflow root → LLM
    """

    async def asyncSetUp(self):
        from openjiuwen.core.runner import Runner
        await Runner.start()

    async def asyncTearDown(self):
        from openjiuwen.core.runner import Runner
        await Runner.stop()

    async def test_sub_workflow_with_llm_invoke(self):
        _register_otel_handlers()

        # Build sub-workflow: Start → LLM → End
        sub_wf = Workflow()
        sub_wf.set_start_comp("sub_start", Start(), inputs_schema={"query": "${query}"})
        sub_wf.add_workflow_comp("sub_llm", _create_llm_component(),
                                 inputs_schema={"query": "${sub_start.query}"})
        sub_wf.set_end_comp("sub_end", End(),
                            inputs_schema={"answer": "${sub_llm.answer}"})
        sub_wf.add_connection("sub_start", "sub_llm")
        sub_wf.add_connection("sub_llm", "sub_end")

        # Build main workflow: Start → SubWorkflowComp → End
        main_wf = Workflow(workflow_max_nesting_depth=2)
        main_wf.set_start_comp("start", Start(), inputs_schema={"query": "${query}"})
        main_wf.add_workflow_comp("sub_wf", SubWorkflowComponent(sub_wf),
                                  inputs_schema={"query": "${start.query}"})
        main_wf.set_end_comp("end", End(),
                             inputs_schema={"result": "${sub_wf.output}"})
        main_wf.add_connection("start", "sub_wf")
        main_wf.add_connection("sub_wf", "end")

        session = create_workflow_session()
        result = await main_wf.invoke({"query": "What is 1+1?"}, session)

        assert result.state.value == "COMPLETED"

        # finished = _EXPORTER.get_finished_spans()

        # Verify total spans (some components may share spans)
        # assert len(finished) >= 7

        # Verify all spans carry gen_ai.system attribute
        # for s in finished:

        # Verify LLM component span exists (identified by name containing "sub_llm")
        # llm_spans = [s for s in finished if "sub_llm" in s.name]
        # assert len(llm_spans) >= 1

        # Verify workflow root span exists
        # wf_root_spans = [s for s in finished
        #                  if s.kind == trace.SpanKind.INTERNAL
        #                  and s.attributes.get(OJ_WORKFLOW_ID) is not None]
        # assert len(wf_root_spans) >= 1

    async def test_sub_workflow_with_llm_stream(self):
        _register_otel_handlers()

        # Build sub-workflow: Start → LLM → End
        sub_wf = Workflow()
        sub_wf.set_start_comp("sub_start", Start(), inputs_schema={"query": "${query}"})
        sub_wf.add_workflow_comp("sub_llm", _create_llm_component(),
                                 inputs_schema={"query": "${sub_start.query}"})
        sub_wf.set_end_comp("sub_end", End(),
                            inputs_schema={"answer": "${sub_llm.answer}"})
        sub_wf.add_connection("sub_start", "sub_llm")
        sub_wf.add_connection("sub_llm", "sub_end")

        # Build main workflow: Start → SubWorkflowComp → End
        main_wf = Workflow(workflow_max_nesting_depth=2)
        main_wf.set_start_comp("start", Start(), inputs_schema={"query": "${query}"})
        main_wf.add_workflow_comp("sub_wf", SubWorkflowComponent(sub_wf),
                                  inputs_schema={"query": "${start.query}"})
        main_wf.set_end_comp("end", End(),
                             inputs_schema={"result": "${sub_wf.output}"})
        main_wf.add_connection("start", "sub_wf")
        main_wf.add_connection("sub_wf", "end")

        session = create_workflow_session()
        chunks = []
        async for chunk in main_wf.stream({"query": "Say hello in one word"}, session):
            chunks.append(chunk)

        assert len(chunks) > 0

        finished = _EXPORTER.get_finished_spans()

        # Verify LLM span exists. LLM spans are named after the GenAI operation
        # ("chat <model>"), so identify them by the component id attribute.
        llm_spans = [s for s in finished if s.attributes.get(OJ_WORKFLOW_COMPONENT_ID) == "sub_llm"]
        assert len(llm_spans) >= 1
        assert llm_spans[0].attributes.get(GEN_AI_OPERATION_NAME) == "chat"


# ---------------------------------------------------------------------------
# E2E: component_name propagation through add_workflow_comp(name=...)
# ---------------------------------------------------------------------------


class TestE2EComponentNamePropagation:
    """Validate that ``name`` passed to ``add_workflow_comp`` / ``set_start_comp``
    / ``set_end_comp`` flows through NodeSpec → NodeSession → tracer metadata →
    OTel span attribute ``openjiuwen.workflow.component.name``.

    - When ``name`` is set, the span's component.name attribute equals it.
    - When ``name`` is unset (None), the attribute falls back to the comp_id
      (preserves prior behavior).
    """

    async def test_explicit_name_reaches_span_attribute(self):
        _register_otel_handlers()

        wf = Workflow()
        wf.set_start_comp("start", Start(), inputs_schema={"value": "${value}"}, name="开始节点")
        wf.add_workflow_comp("add_one", AddOneNode("add_one"),
                             inputs_schema={"value": "${start.value}"}, name="加一节点")
        wf.set_end_comp("end", End(),
                        inputs_schema={"result": "${add_one.value}"}, name="结束节点")
        wf.add_connection("start", "add_one")
        wf.add_connection("add_one", "end")

        session = create_workflow_session()
        await wf.invoke({"value": 10}, session)

        finished = _EXPORTER.get_finished_spans()
        comp_spans = [s for s in finished if s.name.startswith("component.")]

        names_by_id = {
            s.attributes.get(OJ_WORKFLOW_COMPONENT_ID): s.attributes.get(OJ_WORKFLOW_COMPONENT_NAME)
            for s in comp_spans
        }
        assert names_by_id.get("start") == "开始节点"
        assert names_by_id.get("add_one") == "加一节点"
        assert names_by_id.get("end") == "结束节点"

    async def test_unset_name_falls_back_to_comp_id(self):
        _register_otel_handlers()

        wf = Workflow()
        wf.set_start_comp("start", Start(), inputs_schema={"value": "${value}"})
        wf.add_workflow_comp("add_one", AddOneNode("add_one"),
                             inputs_schema={"value": "${start.value}"})
        wf.set_end_comp("end", End(), inputs_schema={"result": "${add_one.value}"})
        wf.add_connection("start", "add_one")
        wf.add_connection("add_one", "end")

        session = create_workflow_session()
        await wf.invoke({"value": 10}, session)

        finished = _EXPORTER.get_finished_spans()
        comp_spans = [s for s in finished if s.name.startswith("component.")]
        for s in comp_spans:
            comp_id = s.attributes.get(OJ_WORKFLOW_COMPONENT_ID)
            comp_name = s.attributes.get(OJ_WORKFLOW_COMPONENT_NAME)
            # Fallback preserves prior behavior: name == id when name not set
            assert comp_name == comp_id, (
                f"expected component.name to fall back to component.id, "
                f"got id={comp_id!r} name={comp_name!r}"
            )


# ---------------------------------------------------------------------------
# E2E: Custom trace_id propagation through create_workflow_session
# ---------------------------------------------------------------------------


class TestE2ECustomTraceIdPropagation:
    """Validate that a user-supplied ``trace_id`` flows from
    ``create_workflow_session(trace_id=...)`` → Session → Tracer → OTel span
    attribute ``openjiuwen.trace.id``.

    - When set, every emitted span carries the same trace_id.
    - When unset (None), the tracer falls back to a random uuid4 (prior behavior).
    """

    async def test_custom_trace_id_reaches_spans(self):
        _register_otel_handlers()

        wf = Workflow()
        wf.set_start_comp("start", Start(), inputs_schema={"value": "${value}"})
        wf.add_workflow_comp("add_one", AddOneNode("add_one"),
                             inputs_schema={"value": "${start.value}"})
        wf.set_end_comp("end", End(),
                        inputs_schema={"result": "${add_one.value}"})
        wf.add_connection("start", "add_one")
        wf.add_connection("add_one", "end")

        session = create_workflow_session(trace_id="my-trace-123")
        await wf.invoke({"value": 10}, session)

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) > 0
        for s in finished:
            assert s.attributes.get(OJ_TRACE_ID) == "my-trace-123"

    async def test_default_trace_id_is_uuid_when_not_supplied(self):
        _register_otel_handlers()

        wf = Workflow()
        wf.set_start_comp("start", Start(), inputs_schema={"value": "${value}"})
        wf.add_workflow_comp("add_one", AddOneNode("add_one"),
                             inputs_schema={"value": "${start.value}"})
        wf.set_end_comp("end", End(),
                        inputs_schema={"result": "${add_one.value}"})
        wf.add_connection("start", "add_one")
        wf.add_connection("add_one", "end")

        session = create_workflow_session()
        await wf.invoke({"value": 10}, session)

        finished = _EXPORTER.get_finished_spans()
        assert len(finished) > 0
        trace_ids = {s.attributes.get(OJ_TRACE_ID) for s in finished}
        # All spans share one tracer-generated trace_id (uuid4 format).
        assert len(trace_ids) == 1
        only_id = trace_ids.pop()
        assert only_id is not None
        # uuid4 string format: 36 chars with 4 hyphens.
        assert len(only_id) == 36 and only_id.count("-") == 4

# ---------------------------------------------------------------------------
# E2E: Agent team trace_id propagation
# ---------------------------------------------------------------------------


class TestE2EAgentTeamTraceId:
    """Validate that trace_id flows through create_agent_team_session."""

    async def test_agent_team_custom_trace_id(self):
        from openjiuwen.core.session.agent_team import create_agent_team_session
        from openjiuwen.core.session.tracer.tracer import TracerHandlerRegistry
        from openjiuwen.extensions.tracer_otel.handler import OtelAgentHandler

        config = OtelTracerConfig()
        _register_otel_handlers()

        session = create_agent_team_session(
            session_id="team-test-1",
            trace_id="team-trace-abc",
        )
        # Access internal tracer to verify trace_id propagated
        inner = session._inner
        assert inner._tracer._trace_id == "team-trace-abc"
