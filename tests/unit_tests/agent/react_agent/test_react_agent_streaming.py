# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
"""Unit tests for ReActAgent streaming (_railed_model_call streaming path).

Covers:
- _streaming=True  -> llm.stream() called, llm_output chunks written
- _streaming=False -> fallback to llm.invoke(), no stream writes
"""
import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from openjiuwen.core.common.exception.errors import FrameworkError
from openjiuwen.core.foundation.llm.model_clients.anthropic_model_client import AnthropicModelClient
from openjiuwen.core.foundation.llm.schema.message import UsageMetadata
from openjiuwen.core.foundation.llm.schema.message_chunk import AssistantMessageChunk
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.foundation.llm.utils.responses_utils import ResponsesStreamParser
from openjiuwen.core.session.agent import create_agent_session
from openjiuwen.core.single_agent.agents.react_agent import ReActAgent, ReActAgentConfig
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, AgentRail, ModelCallInputs
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.core.runner import Runner

from tests.unit_tests.fixtures.mock_llm import MockLLMModel, create_text_response


def _make_agent(agent_id: str = "test_stream_agent", max_tokens: int | None = None) -> ReActAgent:
    card = AgentCard(id=agent_id)
    agent = ReActAgent(card=card)
    config = ReActAgentConfig()
    config.configure_model_client(
        provider="OpenAI",
        api_key="sk-fake",
        api_base="https://api.openai.com/v1",
        model_name="gpt-3.5-turbo",
        verify_ssl=False,
    )
    if max_tokens is not None:
        config.model_config_obj.max_tokens = max_tokens
    config.configure_prompt_template([{"role": "system", "content": "You are a helpful assistant."}])
    agent.configure(config)
    return agent


class _StreamingFinishReasonRail(AgentRail):
    """Capture the final model response seen by after_model_call hooks."""

    def __init__(self):
        self.finish_reasons = []

    async def after_model_call(self, ctx):
        self.finish_reasons.append(ctx.inputs.response.finish_reason)


class _StreamingLatencyRail(AgentRail):
    """Snapshot usage_metadata as seen by after_model_call hooks (tracer path).

    A model_dump() copy freezes the values at hook time — the response object
    itself is mutated by the backfill, so storing the live reference could
    never observe a pre-backfill state.
    """

    def __init__(self):
        self.captured_usages = []

    async def after_model_call(self, ctx):
        usage = ctx.inputs.response.usage_metadata
        self.captured_usages.append(usage.model_dump() if usage else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["aclose", "cancel"])
async def test_public_stream_joins_producer_when_consumer_stops(mode):
    stopped = asyncio.Event()
    waiting = asyncio.Event()

    async def model_stream(*args, **kwargs):
        try:
            yield AssistantMessageChunk(content="partial", finish_reason="null")
            waiting.set()
            await asyncio.Event().wait()
        finally:
            stopped.set()

    await Runner.start()
    try:
        agent = _make_agent("producer-cancel-test")
        with patch("openjiuwen.core.foundation.llm.model.Model.stream", side_effect=model_stream):
            stream = agent.stream({"query": "read", "conversation_id": "producer-test"})
            chunk = await anext(stream)
            assert chunk.type == "llm_output"
            await asyncio.wait_for(waiting.wait(), 1)
            if mode == "aclose":
                await stream.aclose()
            else:
                consumer = asyncio.create_task(anext(stream))
                await asyncio.sleep(0)
                consumer.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await consumer
            assert stopped.is_set()
            assert stream.ag_frame is None
            with pytest.raises(StopAsyncIteration):
                await anext(stream)
    finally:
        await Runner.stop()


class _FakeContext:
    def session_id(self):
        return "streaming-test-session"

    async def get_context_window(self, **kwargs):
        return self

    def get_messages(self):
        return []

    def get_tools(self):
        return []


class _FakeSession:
    async def write_stream(self, frame):
        return None


class TestReActAgentStreaming(unittest.IsolatedAsyncioTestCase):
    """Verify that _railed_model_call uses llm.stream() when _streaming=True."""

    async def asyncSetUp(self):
        os.environ.setdefault("LLM_SSL_VERIFY", "false")
        await Runner.start()

    async def asyncTearDown(self):
        await Runner.stop()

    @pytest.mark.asyncio
    async def test_streaming_writes_llm_output_chunks_to_session(self):
        """When _streaming=True, llm.stream() is called and llm_output frames are written."""
        mock_llm = MockLLMModel()
        mock_llm.set_responses([create_text_response("Hello from streaming!")])

        written_frames = []

        with patch(
            "openjiuwen.core.foundation.llm.model.Model.invoke",
            side_effect=mock_llm.invoke,
        ), patch(
            "openjiuwen.core.foundation.llm.model.Model.stream",
            side_effect=mock_llm.stream,
        ):
            agent = _make_agent("agent_stream_llm_output")
            session = create_agent_session(
                session_id="sess_stream_001",
                card=AgentCard(id="agent_stream_llm_output"),
            )
            await session.pre_run(inputs={"query": "hi"})

            original_write = session.write_stream

            async def capture(frame):
                written_frames.append(frame)
                return await original_write(frame)

            session.write_stream = capture
            result = await agent.invoke({"query": "hi"}, session=session, _streaming=True)

        self.assertEqual(result.get("result_type"), "answer")
        self.assertIn("Hello from streaming!", result.get("output", ""))

        llm_output_frames = [f for f in written_frames if hasattr(f, "type") and f.type == "llm_output"]
        self.assertGreater(len(llm_output_frames), 0)
        streamed_text = "".join(f.payload.get("content", "") for f in llm_output_frames)
        self.assertIn("Hello from streaming!", streamed_text)

    @pytest.mark.asyncio
    async def test_streaming_preserves_finish_reason_for_after_model_call(self):
        """The final AssistantMessage should keep the accumulated chunk finish_reason."""
        agent = _make_agent("agent_stream_finish_reason")
        rail = _StreamingFinishReasonRail()
        await agent.register_rail(rail)

        async def streaming_chunks(*args, **kwargs):
            yield AssistantMessageChunk(content="partial ", finish_reason="null")
            yield AssistantMessageChunk(content="done", finish_reason="stop")

        async def unexpected_invoke(*args, **kwargs):
            raise AssertionError("invoke() should not be used for streaming")

        ctx = AgentCallbackContext(
            agent=agent,
            session=_FakeSession(),
            context=_FakeContext(),
            inputs=ModelCallInputs(messages=[], tools=[]),
            extra={"_streaming": True},
        )

        with patch(
            "openjiuwen.core.foundation.llm.model.Model.stream",
            side_effect=streaming_chunks,
        ), patch(
            "openjiuwen.core.foundation.llm.model.Model.invoke",
            side_effect=unexpected_invoke,
        ):
            result = await agent._railed_model_call(ctx)

        self.assertEqual(result.content, "partial done")
        self.assertEqual(result.finish_reason, "stop")
        self.assertEqual(rail.finish_reasons, ["stop"])

    @pytest.mark.asyncio
    async def test_streaming_partial_answer_with_configured_output_limit_raises(self):
        """A configured output limit must fail the agent turn after partial streamed text."""
        agent = _make_agent("agent_stream_output_limit", max_tokens=10)

        async def streaming_chunks(*args, **kwargs):
            yield AssistantMessageChunk(content="partial ", finish_reason="null")
            yield AssistantMessageChunk(
                content="answer",
                finish_reason="length",
                usage_metadata=UsageMetadata(output_tokens=10),
            )

        ctx = AgentCallbackContext(
            agent=agent,
            session=_FakeSession(),
            context=_FakeContext(),
            inputs=ModelCallInputs(messages=[], tools=[]),
            extra={"_streaming": True},
        )

        with patch(
            "openjiuwen.core.foundation.llm.model.Model.stream",
            side_effect=streaming_chunks,
        ), pytest.raises(FrameworkError, match="output limit"):
            await agent._railed_model_call(ctx)

    @pytest.mark.asyncio
    async def test_streaming_backfills_latency_into_usage_metadata(self):
        """TTFT / inter-token latency must land on usage_metadata (#1833).

        tracer_otel reads first_token_time / inter_token_latency_ms from the
        response at AFTER_MODEL_CALL time, so the streaming path must backfill
        them before the response reaches after_model_call hooks; perf_metrics
        alone only feeds the UI stream channel.
        """
        agent = _make_agent("agent_stream_latency")
        rail = _StreamingLatencyRail()
        await agent.register_rail(rail)

        async def streaming_chunks(*args, **kwargs):
            yield AssistantMessageChunk(content="partial ", finish_reason="null")
            await asyncio.sleep(0.001)
            yield AssistantMessageChunk(
                content="done",
                finish_reason="stop",
                usage_metadata=UsageMetadata(
                    model_name="test-model", input_tokens=10, output_tokens=5
                ),
            )

        ctx = AgentCallbackContext(
            agent=agent,
            session=_FakeSession(),
            context=_FakeContext(),
            inputs=ModelCallInputs(messages=[], tools=[]),
            extra={"_streaming": True},
        )

        with patch(
            "openjiuwen.core.foundation.llm.model.Model.stream",
            side_effect=streaming_chunks,
        ):
            result = await agent._railed_model_call(ctx)

        usage = result.usage_metadata
        self.assertIsNotNone(usage)
        # ttft_seconds is the explicit "delay" field (gen_ai.response.time_to_first_chunk
        # semconv unit is seconds); the fake stream answers in milliseconds, so a
        # seconds value must stay well under 1.0 — a raw ms write fails this
        # magnitude lock. first_token_time keeps its "first token instant"
        # contract and must NOT be reused as a delay carrier.
        self.assertIsNotNone(usage.ttft_seconds)
        self.assertGreaterEqual(float(usage.ttft_seconds), 0.0)
        self.assertLess(float(usage.ttft_seconds), 1.0)
        self.assertEqual(usage.first_token_time, "")
        # total latency is backfilled too (seconds), so the span never sees
        # "TTFT present, total latency 0".
        self.assertGreater(float(usage.total_latency), 0.0)
        self.assertLess(float(usage.total_latency), 1.0)
        self.assertIsNotNone(usage.inter_token_latency_ms)
        self.assertGreaterEqual(usage.inter_token_latency_ms, 0.0)
        self.assertLess(usage.inter_token_latency_ms, 1000.0)
        # after_model_call hooks (OtelRail -> on_llm_end) already observed
        # the backfilled values — the rail snapshots a copy at hook time, so
        # equality proves the backfill happened before after_model_call.
        self.assertEqual(len(rail.captured_usages), 1)
        self.assertEqual(
            rail.captured_usages[0]["ttft_seconds"], usage.ttft_seconds
        )
        self.assertEqual(
            rail.captured_usages[0]["inter_token_latency_ms"],
            usage.inter_token_latency_ms,
        )

    @pytest.mark.asyncio
    async def test_no_session_falls_back_to_invoke(self):
        """When _streaming is False (default), llm.invoke() is used instead of stream()."""
        mock_llm = MockLLMModel()
        mock_llm.set_responses([create_text_response("Fallback answer.")])

        stream_call_count = {"n": 0}
        invoke_call_count = {"n": 0}
        original_stream = mock_llm.stream
        original_invoke = mock_llm.invoke

        async def counting_stream(*args, **kwargs):
            stream_call_count["n"] += 1
            async for chunk in original_stream(*args, **kwargs):
                yield chunk

        async def counting_invoke(*args, **kwargs):
            invoke_call_count["n"] += 1
            return await original_invoke(*args, **kwargs)

        with patch(
            "openjiuwen.core.foundation.llm.model.Model.stream",
            side_effect=counting_stream,
        ), patch(
            "openjiuwen.core.foundation.llm.model.Model.invoke",
            side_effect=counting_invoke,
        ):
            agent = _make_agent("agent_no_session")
            result = await agent.invoke({"query": "hello"}, session=None)

        self.assertEqual(result.get("result_type"), "answer")
        self.assertIn("Fallback answer.", result.get("output", ""))
        self.assertEqual(stream_call_count["n"], 0, "stream() must NOT be called when session is None")
        self.assertEqual(invoke_call_count["n"], 1, "invoke() must be called once as fallback")


class TestReActAgentToolCallsDeltaEmit(unittest.IsolatedAsyncioTestCase):
    """Verify that tool_calls deltas are emitted as llm_output frames (FEAT-147)."""

    async def asyncSetUp(self):
        os.environ.setdefault("LLM_SSL_VERIFY", "false")
        await Runner.start()

    async def asyncTearDown(self):
        await Runner.stop()

    def _make_tool_call_chunk(
        self, *, id: str = "", name: str = "", arguments: str = "", index: int = 0
    ) -> AssistantMessageChunk:
        tc = ToolCall(id=id, type="function", name=name, arguments=arguments, index=index)
        return AssistantMessageChunk(content="", tool_calls=[tc], finish_reason="null")

    @pytest.mark.asyncio
    async def test_tool_calls_delta_frames_emitted(self):
        """4 non-empty deltas produce 4 llm_output frames with tool_calls payload."""
        agent = _make_agent("agent_tc_delta_emit")
        written_frames = []

        async def streaming_chunks(*args, **kwargs):
            yield self._make_tool_call_chunk(id="c1", name="search", arguments="")
            yield self._make_tool_call_chunk(id="c1", name="", arguments='{"q":')
            yield self._make_tool_call_chunk(id="c1", name="", arguments='"hello"')
            yield self._make_tool_call_chunk(id="c1", name="", arguments="}")
            # Trailing empty delta — should be filtered
            yield self._make_tool_call_chunk(id="c1", name="", arguments="")

        ctx = AgentCallbackContext(
            agent=agent,
            session=_FakeSession(),
            context=_FakeContext(),
            inputs=ModelCallInputs(messages=[], tools=[]),
            extra={"_streaming": True},
        )

        original_write = ctx.session.write_stream

        async def capture(frame):
            written_frames.append(frame)
            return await original_write(frame)

        ctx.session.write_stream = capture

        with patch(
            "openjiuwen.core.foundation.llm.model.Model.stream",
            side_effect=streaming_chunks,
        ), patch(
            "openjiuwen.core.foundation.llm.model.Model.invoke",
            side_effect=AsyncMock(),
        ):
            await agent._railed_model_call(ctx)

        tc_frames = [
            f for f in written_frames
            if hasattr(f, "type") and f.type == "llm_output" and "tool_calls" in f.payload
        ]
        # Pass-through: every chunk with tool_calls yields one frame, including
        # the trailing empty delta (the frontend decides what to render).
        self.assertEqual(len(tc_frames), 5)
        # Each frame carries that chunk's fragment, not a cumulative value
        args = [f.payload["tool_calls"][0]["arguments"] for f in tc_frames]
        self.assertEqual(args, ["", '{"q":', '"hello"', "}", ""])
        # result_type is present
        for f in tc_frames:
            self.assertEqual(f.payload.get("result_type"), "answer")
            self.assertNotIn("content", f.payload)

    @pytest.mark.asyncio
    async def test_tool_calls_delta_frame_dict_shape(self):
        """Frame elements are plain dicts; None id is omitted; empty string id is kept."""
        agent = _make_agent("agent_tc_dict_shape")
        written_frames = []

        async def streaming_chunks(*args, **kwargs):
            # id=None → no "id" key in dict
            tc = ToolCall(id=None, type="function", name="f", arguments="", index=0)
            yield AssistantMessageChunk(content="", tool_calls=[tc], finish_reason="null")
            # id="" → "id": "" kept
            yield self._make_tool_call_chunk(id="", name="", arguments="frag")

        ctx = AgentCallbackContext(
            agent=agent,
            session=_FakeSession(),
            context=_FakeContext(),
            inputs=ModelCallInputs(messages=[], tools=[]),
            extra={"_streaming": True},
        )

        async def capture(frame):
            written_frames.append(frame)

        ctx.session.write_stream = capture

        with patch(
            "openjiuwen.core.foundation.llm.model.Model.stream",
            side_effect=streaming_chunks,
        ), patch(
            "openjiuwen.core.foundation.llm.model.Model.invoke",
            side_effect=AsyncMock(),
        ):
            await agent._railed_model_call(ctx)

        tc_frames = [
            f for f in written_frames
            if hasattr(f, "type") and f.type == "llm_output" and "tool_calls" in f.payload
        ]
        self.assertEqual(len(tc_frames), 2)
        # Pass-through: elements are model_dump(exclude_none=True), nothing stripped
        self.assertEqual(
            tc_frames[0].payload["tool_calls"],
            [{"type": "function", "name": "f", "arguments": "", "index": 0}],
        )
        # id=None → no "id" key; id="" → "id": "" kept
        second = tc_frames[1].payload["tool_calls"][0]
        self.assertEqual(second.get("id"), "")

    @pytest.mark.asyncio
    async def test_tool_calls_delta_sets_visible_output_flag(self):
        """Tool-calls-only stream sets MODEL_VISIBLE_OUTPUT_EMITTED_KEY to True (R4)."""
        agent = _make_agent("agent_tc_visible_flag")

        async def streaming_chunks(*args, **kwargs):
            yield self._make_tool_call_chunk(id="c1", name="search", arguments="")
            yield self._make_tool_call_chunk(id="c1", name="", arguments='{"q":"x"}')

        ctx = AgentCallbackContext(
            agent=agent,
            session=_FakeSession(),
            context=_FakeContext(),
            inputs=ModelCallInputs(messages=[], tools=[]),
            extra={"_streaming": True},
        )

        with patch(
            "openjiuwen.core.foundation.llm.model.Model.stream",
            side_effect=streaming_chunks,
        ), patch(
            "openjiuwen.core.foundation.llm.model.Model.invoke",
            side_effect=AsyncMock(),
        ):
            await agent._railed_model_call(ctx)

        self.assertTrue(ctx.extra.get("_model_visible_output_emitted"))

    @pytest.mark.asyncio
    async def test_tool_calls_parallel_two_indices(self):
        """Two tool_calls with different indices in one chunk produce one frame with both."""
        agent = _make_agent("agent_tc_parallel")
        written_frames = []

        async def streaming_chunks(*args, **kwargs):
            tc0 = ToolCall(id="c0", type="function", name="search", arguments="", index=0)
            tc1 = ToolCall(id="c1", type="function", name="write", arguments="", index=1)
            yield AssistantMessageChunk(content="", tool_calls=[tc0, tc1], finish_reason="null")

        ctx = AgentCallbackContext(
            agent=agent,
            session=_FakeSession(),
            context=_FakeContext(),
            inputs=ModelCallInputs(messages=[], tools=[]),
            extra={"_streaming": True},
        )

        async def capture(frame):
            written_frames.append(frame)

        ctx.session.write_stream = capture

        with patch(
            "openjiuwen.core.foundation.llm.model.Model.stream",
            side_effect=streaming_chunks,
        ), patch(
            "openjiuwen.core.foundation.llm.model.Model.invoke",
            side_effect=AsyncMock(),
        ):
            await agent._railed_model_call(ctx)

        tc_frames = [
            f for f in written_frames
            if hasattr(f, "type") and f.type == "llm_output" and "tool_calls" in f.payload
        ]
        self.assertEqual(len(tc_frames), 1)
        self.assertEqual(len(tc_frames[0].payload["tool_calls"]), 2)
        self.assertEqual(
            tc_frames[0].payload["tool_calls"],
            [
                {"id": "c0", "type": "function", "name": "search", "arguments": "", "index": 0},
                {"id": "c1", "type": "function", "name": "write", "arguments": "", "index": 1},
            ],
        )

    @pytest.mark.asyncio
    async def test_tool_calls_accumulated_unchanged(self):
        """Accumulated tool_calls match pre-change behaviour (full arguments JSON)."""
        agent = _make_agent("agent_tc_accumulate")

        async def streaming_chunks(*args, **kwargs):
            yield self._make_tool_call_chunk(id="c1", name="search", arguments="")
            yield self._make_tool_call_chunk(id="c1", name="", arguments='{"q":')
            yield self._make_tool_call_chunk(id="c1", name="", arguments='"hello"')
            yield self._make_tool_call_chunk(id="c1", name="", arguments="}")
            yield AssistantMessageChunk(content="", finish_reason="tool_calls")

        ctx = AgentCallbackContext(
            agent=agent,
            session=_FakeSession(),
            context=_FakeContext(),
            inputs=ModelCallInputs(messages=[], tools=[]),
            extra={"_streaming": True},
        )

        with patch(
            "openjiuwen.core.foundation.llm.model.Model.stream",
            side_effect=streaming_chunks,
        ), patch(
            "openjiuwen.core.foundation.llm.model.Model.invoke",
            side_effect=AsyncMock(),
        ):
            result = await agent._railed_model_call(ctx)

        self.assertEqual(len(result.tool_calls), 1)
        self.assertEqual(result.tool_calls[0].id, "c1")
        self.assertEqual(result.tool_calls[0].name, "search")
        self.assertEqual(result.tool_calls[0].arguments, '{"q":"hello"}')

    @pytest.mark.asyncio
    async def test_reasoning_content_and_tool_frames_share_contiguous_indices(self):
        """Reasoning, content, and tool deltas share one gapless frame sequence."""
        agent = _make_agent("agent_tc_mixed_indices")
        written_frames = []

        async def streaming_chunks(*args, **kwargs):
            yield AssistantMessageChunk(
                content="", reasoning_content="think", finish_reason="null"
            )
            yield self._make_tool_call_chunk(id="c1", name="search", arguments="")
            yield AssistantMessageChunk(content="answer", finish_reason="null")
            yield self._make_tool_call_chunk(id="c1", name="", arguments='{"q":"x"}')
            yield self._make_tool_call_chunk(id="", name="", arguments="")

        ctx = AgentCallbackContext(
            agent=agent,
            session=_FakeSession(),
            context=_FakeContext(),
            inputs=ModelCallInputs(messages=[], tools=[]),
            extra={"_streaming": True},
        )

        async def capture(frame):
            written_frames.append(frame)

        ctx.session.write_stream = capture

        with patch(
            "openjiuwen.core.foundation.llm.model.Model.stream",
            side_effect=streaming_chunks,
        ), patch(
            "openjiuwen.core.foundation.llm.model.Model.invoke",
            side_effect=AsyncMock(),
        ):
            await agent._railed_model_call(ctx)

        self.assertEqual(
            [frame.type for frame in written_frames],
            ["llm_reasoning", "llm_output", "llm_output", "llm_output", "llm_output"],
        )
        self.assertEqual([frame.index for frame in written_frames], [0, 1, 2, 3, 4])

    @pytest.mark.asyncio
    async def test_anthropic_chunks_emit_incremental_react_frames(self):
        """Anthropic provider chunks drive four incremental ReAct tool frames."""
        client = AnthropicModelClient.__new__(AnthropicModelClient)
        state = {}
        events = [
            SimpleNamespace(
                type="content_block_start",
                index=0,
                content_block=SimpleNamespace(
                    type="tool_use", id="tu_1", name="search", input={}
                ),
            ),
            SimpleNamespace(
                type="content_block_delta",
                index=0,
                delta=SimpleNamespace(type="input_json_delta", partial_json='{"q":'),
            ),
            SimpleNamespace(
                type="content_block_delta",
                index=0,
                delta=SimpleNamespace(type="input_json_delta", partial_json='"hello"'),
            ),
            SimpleNamespace(
                type="content_block_delta",
                index=0,
                delta=SimpleNamespace(type="input_json_delta", partial_json="}"),
            ),
            SimpleNamespace(type="content_block_stop", index=0),
        ]
        chunks = [client._event_to_chunk(event, state) for event in events]
        agent = _make_agent("agent_tc_anthropic_link")
        written_frames = []

        async def streaming_chunks(*args, **kwargs):
            for chunk in chunks:
                if chunk is not None:
                    yield chunk

        ctx = AgentCallbackContext(
            agent=agent,
            session=_FakeSession(),
            context=_FakeContext(),
            inputs=ModelCallInputs(messages=[], tools=[]),
            extra={"_streaming": True},
        )

        async def capture(frame):
            written_frames.append(frame)

        ctx.session.write_stream = capture

        with patch(
            "openjiuwen.core.foundation.llm.model.Model.stream",
            side_effect=streaming_chunks,
        ), patch(
            "openjiuwen.core.foundation.llm.model.Model.invoke",
            side_effect=AsyncMock(),
        ):
            result = await agent._railed_model_call(ctx)

        tool_frames = [frame for frame in written_frames if "tool_calls" in frame.payload]
        # Three argument deltas mirrored on provider_metadata, then the complete
        # call at block stop — forwarded as-is, four frames in total.
        self.assertEqual(len(tool_frames), 4)
        self.assertEqual(
            [frame.payload["tool_calls"][0]["arguments"] for frame in tool_frames],
            ['{"q":', '"hello"', "}", '{"q":"hello"}'],
        )
        # The delta frames are self-describing (id/name on each), the final
        # frame is the assembled ToolCall.
        self.assertEqual(
            [frame.payload["tool_calls"][0]["name"] for frame in tool_frames],
            ["search", "search", "search", "search"],
        )
        # Accumulation is untouched by the display mirror.
        self.assertEqual(result.tool_calls[0].name, "search")
        self.assertEqual(result.tool_calls[0].arguments, '{"q":"hello"}')

    @pytest.mark.asyncio
    async def test_responses_chunks_preserve_tool_indices_in_react_frames(self):
        """Responses output_index survives ReAct emission for sequential tool calls."""
        parser = ResponsesStreamParser()

        def function_call(item_id, call_id, name, arguments):
            return {
                "type": "function_call",
                "id": item_id,
                "call_id": call_id,
                "name": name,
                "arguments": arguments,
            }

        events = [
            {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": function_call("fc_1", "call_1", "read", ""),
            },
            {
                "type": "response.function_call_arguments.delta",
                "item_id": "fc_1",
                "delta": '{"p":1}',
            },
            {
                "type": "response.output_item.done",
                "item": function_call("fc_1", "call_1", "read", '{"p":1}'),
            },
            {
                "type": "response.output_item.added",
                "output_index": 1,
                "item": function_call("fc_2", "call_2", "write", ""),
            },
            {
                "type": "response.function_call_arguments.delta",
                "item_id": "fc_2",
                "delta": '{"p":2}',
            },
            {
                "type": "response.output_item.done",
                "item": function_call("fc_2", "call_2", "write", '{"p":2}'),
            },
        ]
        chunks = [parser.parse(event) for event in events]
        agent = _make_agent("agent_tc_responses_link")
        written_frames = []

        async def streaming_chunks(*args, **kwargs):
            for chunk in chunks:
                if chunk is not None:
                    yield chunk

        ctx = AgentCallbackContext(
            agent=agent,
            session=_FakeSession(),
            context=_FakeContext(),
            inputs=ModelCallInputs(messages=[], tools=[]),
            extra={"_streaming": True},
        )

        async def capture(frame):
            written_frames.append(frame)

        ctx.session.write_stream = capture

        with patch(
            "openjiuwen.core.foundation.llm.model.Model.stream",
            side_effect=streaming_chunks,
        ), patch(
            "openjiuwen.core.foundation.llm.model.Model.invoke",
            side_effect=AsyncMock(),
        ):
            result = await agent._railed_model_call(ctx)

        tool_frames = [frame for frame in written_frames if "tool_calls" in frame.payload]
        # Pass-through: every chunk with tool_calls yields one frame. The parser
        # emits three per call (item added / arguments delta / item done), so
        # the done-frame for call 1 sits between the two calls' index values.
        self.assertEqual(
            [frame.payload["tool_calls"][0]["index"] for frame in tool_frames],
            [0, 0, 0, 1, 1, 1],
        )
        # response_item_id is not stripped: pass-through means pass-through.
        self.assertEqual(
            [frame.payload["tool_calls"][0].get("response_item_id") for frame in tool_frames],
            ["fc_1", "fc_1", "fc_1", "fc_2", "fc_2", "fc_2"],
        )
        self.assertEqual(len(result.tool_calls), 2)
        self.assertEqual([call.index for call in result.tool_calls], [0, 1])
        self.assertEqual(
            [call.arguments for call in result.tool_calls], ['{"p":1}', '{"p":2}']
        )


if __name__ == "__main__":
    pytest.main([__file__, "-v", "-s"])
