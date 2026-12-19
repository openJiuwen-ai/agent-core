import asyncio

import pytest

from openjiuwen.core.foundation.llm import AssistantMessage, UserMessage
from openjiuwen.core.session.agent import create_agent_session
from openjiuwen.core.single_agent.legacy import AgentConfig
from openjiuwen.core.session import Config
from openjiuwen.core.single_agent import AgentCard, Session
from openjiuwen.core.common.logging import logger
from openjiuwen.core.session.stream import CustomSchema
from openjiuwen.core.session.tracer import decorate_model_with_trace
from openjiuwen.core.workflow import Workflow
from tests.unit_tests.core.session.tracer.mock_node_with_tracer import StreamNodeWithTracer
from tests.unit_tests.core.session.tracer.test_workflow_tracer import record_tracer_info
from tests.unit_tests.core.workflow.mock_nodes import MockStartNode, MockEndNode

# Simulated in-flight work between the on_*_start and on_*_end trace
# triggers. Only the recorded tracer chunks are asserted, never the wall
# time, so this just has to be a real suspension point.
_MOCK_WORK_DELAY = 0.01


class MockLLM:
    def __init__(self, tracer):
        self.tracer = tracer

    async def stream(self, span):
        try:
            await self.tracer.trigger("tracer_agent", "on_llm_start", span=span, inputs={"llm": "mock llm"},
                                      instance_info={"class_name": "Openai"})
            await asyncio.sleep(_MOCK_WORK_DELAY)
        except Exception as e:
            await self.tracer.trigger("tracer_agent", "on_llm_error", span=span, error=e,
                                      )
            raise e
        finally:
            await self.tracer.trigger("tracer_agent", "on_llm_end", span=span, outputs={"outputs": "mock llm"},
                                      )


class MockPlugin:
    def __init__(self, tracer):
        self.tracer = tracer

    async def stream(self, span):
        try:
            await self.tracer.trigger("tracer_agent", "on_plugin_start", span=span, inputs={"llm": "mock tool"},
                                      instance_info={"class_name": "RestFulAPI"})
            await asyncio.sleep(_MOCK_WORK_DELAY)
        except Exception as e:
            await self.tracer.trigger("tracer_agent", "on_plugin_error", span=span, error=e,
                                      )
            raise e
        finally:
            await self.tracer.trigger("tracer_agent", "on_plugin_end", span=span, outputs={"outputs": "mock tool"},
                                      )


class TestAgent:

    """
    Agent(llm -> tool -> workflow)
    """

    @pytest.fixture(autouse=True)
    def setUp(self):
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self.tracer_chunks = []

    def tearDown(self):
        record_tracer_info(self.tracer_chunks, "test_agent_workflow_seq_exec_stream_workflow_with_tracer.json")

    async def run_workflow_seq_exec_stream_workflow_with_tracer(self, context: Session):
        """
        start -> a -> b -> end
        """

        # workflow与agent共用一个tracer
        workflow_session = context.create_workflow_session()

        flow = Workflow()
        flow.set_start_comp("start", MockStartNode("start"),
                            inputs_schema={
                                "a": "${a}",
                                "b": "${b}",
                                "c": 1,
                                "d": [1, 2, 3]})

        node_a_expected_datas = [
            {"node_id": "a", "id": 1, "data": "1"},
            {"node_id": "a", "id": 2, "data": "2"},
        ]
        node_a_expected_datas_model = [CustomSchema(**item) for item in node_a_expected_datas]
        flow.add_workflow_comp("a", StreamNodeWithTracer("a", node_a_expected_datas),
                               inputs_schema={
                                   "aa": "${start.a}",
                                   "ac": "${start.c}"})

        node_b_expected_datas = [
            {"node_id": "b", "id": 1, "data": "1"},
            {"node_id": "b", "id": 2, "data": "2"},
        ]
        node_b_expected_datas_model = [CustomSchema(**item) for item in node_b_expected_datas]
        flow.add_workflow_comp("b", StreamNodeWithTracer("b", node_b_expected_datas),
                               inputs_schema={
                                   "ba": "${a.aa}",
                                   "bc": "${a.ac}"})

        flow.set_end_comp("end", MockEndNode("end"),
                          inputs_schema={
                              "result": "${b.ba}"})

        flow.add_connection("start", "a")
        flow.add_connection("a", "b")
        flow.add_connection("b", "end")

        expected_datas_model = {
            "a": node_a_expected_datas_model,
            "b": node_b_expected_datas_model
        }
        index_dict = {key: 0 for key in expected_datas_model.keys()}

        async for chunk in flow.stream({"a": 1, "b": "haha"}, workflow_session):
            if isinstance(chunk, CustomSchema):
                node_id = chunk.node_id
                index = index_dict[node_id]
                assert chunk == expected_datas_model[node_id][index], f"Mismatch at node {node_id} index {index}"
                logger.info(f"stream chunk: {chunk}")
                index_dict[node_id] = index_dict[node_id] + 1

    async def run_agent_workflow_seq_exec_stream_workflow_with_tracer(self):
        # context手动初始化tracer，agent和workflow共用一个tracer
        config = Config()
        config.set_agent_config(AgentConfig(id="test_agent_checkpoint"))
        agent_session = create_agent_session(session_id="test", card=AgentCard(id="test_agent_checkpoint"))
        await agent_session.pre_run()
        self.tracer = agent_session._inner.tracer()

        agent_span = self.tracer.tracer_agent_span_manager.create_agent_span()
        try:
            await self.tracer.trigger("tracer_agent", "on_chain_start", span=agent_span,
                                      inputs={"input": "mock chain"},
                                      instance_info={"class_name": "Agent"})  # class_name为必选参数

            # 模拟需要运行llm、tool
            for runner in [MockLLM(self.tracer), MockPlugin(self.tracer)]:
                runner_span = self.tracer.tracer_agent_span_manager.create_agent_span(agent_span)  # 用于记录父子span关系
                await runner.stream(runner_span)

            # 模拟运行workflow
            await self.run_workflow_seq_exec_stream_workflow_with_tracer(agent_session)

            await self.tracer.trigger("tracer_agent", "on_chain_end", span=agent_span,
                                      outputs={"outputs": "mock chain"},
                                      )

        except Exception as e:
            await self.tracer.trigger("tracer_agent", "on_chain_error", span=agent_span, error=e,
                                      )
            raise e
        finally:
            await agent_session.post_run()

    async def get_stream_output(self):
        async for item in self.tracer._stream_writer_manager.stream_output(need_close=True):
            self.tracer_chunks.append(item)

    def test_agent_workflow_seq_exec_stream_workflow_with_tracer(self):
        async def main():
            task1 = asyncio.create_task(self.run_agent_workflow_seq_exec_stream_workflow_with_tracer())
            task2 = asyncio.create_task(self.get_stream_output())
            await asyncio.gather(task1, task2)

        self.loop.run_until_complete(main())


_SAVED_ITEMS = {"version": 1, "items": [{"type": "reasoning", "encrypted_content": "gAAAA"}, {"type": "message"}]}


class _ResponsesModel:
    """Replies with saved items and hands the reply to the tracer, as the Responses client does."""

    async def invoke(self, messages, **kwargs):
        reply = AssistantMessage(content="Done.", metadata={"responses_items": _SAVED_ITEMS})
        await kwargs["tracer_record_data"](llm_response=reply)
        return reply

    async def stream(self, messages, **kwargs):
        yield AssistantMessage(content="Done.")


@pytest.mark.asyncio
async def test_llm_frames_show_saved_reply_items_as_a_summary():
    session = create_agent_session(session_id="saved_items", card=AgentCard(id="saved_items_agent"))
    await session.pre_run()
    frames = []

    async def read_frames():
        async for frame in session._inner.tracer()._stream_writer_manager.stream_output(need_close=True):
            frames.append(frame)

    reader = asyncio.create_task(read_frames())
    earlier = AssistantMessage(content="Earlier.", metadata={"responses_items": _SAVED_ITEMS})
    await decorate_model_with_trace(_ResponsesModel(), session).invoke([UserMessage(content="Hi"), earlier])
    await session.post_run()
    await reader

    # The history, the reply handed over during the call, and the reply returned.
    summary = {"count": 2, "types": ["reasoning", "message"]}
    end = frames[-1].payload
    assert end["inputs"]["inputs"][1]["metadata"]["responses_items"] == summary
    assert end["onInvokeData"][0]["llm_response"]["metadata"]["responses_items"] == summary
    assert end["outputs"]["outputs"]["metadata"]["responses_items"] == summary
    assert "gAAAA" not in str([frame.payload for frame in frames])
