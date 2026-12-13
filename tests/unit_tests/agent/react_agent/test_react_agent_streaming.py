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
from unittest.mock import patch

import pytest

from openjiuwen.core.common.exception.errors import FrameworkError
from openjiuwen.core.foundation.llm import ToolCall
from openjiuwen.core.foundation.llm.schema.message import UsageMetadata
from openjiuwen.core.foundation.llm.schema.message_chunk import AssistantMessageChunk
from openjiuwen.core.runner import Runner
from openjiuwen.core.session.agent import create_agent_session
from openjiuwen.core.single_agent.agents.react_agent import ReActAgent, ReActAgentConfig
from openjiuwen.core.single_agent.rail.base import (
    MODEL_VISIBLE_OUTPUT_EMITTED_KEY,
    AgentCallbackContext,
    AgentRail,
    ModelCallInputs,
)
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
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
    async def test_streaming_writes_tool_call_deltas_to_session(self):
        """Tool-call deltas reach the session as llm_output frames (FEAT-147).

        Mirrors content streaming: each chunk carrying ``tool_calls`` produces
        one frame whose payload holds the per-call delta list, and the frame
        index keeps increasing across reasoning/content/tool-call frames.
        """
        agent = _make_agent("agent_stream_tool_call_deltas")
        frames = []

        class _CaptureSession(_FakeSession):
            async def write_stream(self, frame):
                frames.append(frame)

        async def streaming_chunks(*args, **kwargs):
            yield AssistantMessageChunk(reasoning_content="Let me look.", finish_reason="null")
            yield AssistantMessageChunk(content="Checking.", finish_reason="null")
            yield AssistantMessageChunk(
                tool_calls=[ToolCall(id="call_1", type="function", name="lookup", arguments='{"x": ')],
                finish_reason="null",
            )
            yield AssistantMessageChunk(
                tool_calls=[ToolCall(id="call_1", type="function", name="", arguments="1}")],
                finish_reason="null",
            )
            yield AssistantMessageChunk(finish_reason="tool_calls")

        ctx = AgentCallbackContext(
            agent=agent,
            session=_CaptureSession(),
            context=_FakeContext(),
            inputs=ModelCallInputs(messages=[], tools=[]),
            extra={"_streaming": True},
        )

        with patch(
            "openjiuwen.core.foundation.llm.model.Model.stream",
            side_effect=streaming_chunks,
        ):
            result = await agent._railed_model_call(ctx)

        self.assertEqual(
            [f.type for f in frames],
            ["llm_reasoning", "llm_output", "llm_output", "llm_output"],
        )
        self.assertEqual([f.index for f in frames], [0, 1, 2, 3])
        self.assertEqual(frames[1].payload, {"content": "Checking.", "result_type": "answer"})
        self.assertEqual(
            frames[2].payload,
            {
                "tool_calls": [
                    {"id": "call_1", "type": "function", "name": "lookup",
                     "arguments": '{"x": ', "index": None, "response_item_id": None,
                     "provider_index": None}
                ],
                "result_type": "answer",
            },
        )
        self.assertEqual(
            frames[3].payload,
            {
                "tool_calls": [
                    {"id": "call_1", "type": "function", "name": "",
                     "arguments": "1}", "index": None, "response_item_id": None,
                     "provider_index": None}
                ],
                "result_type": "answer",
            },
        )
        # The accumulated AssistantMessage still carries the assembled call.
        self.assertEqual(result.tool_calls[0].name, "lookup")
        self.assertEqual(result.tool_calls[0].arguments, '{"x": 1}')
        self.assertEqual(ctx.extra[MODEL_VISIBLE_OUTPUT_EMITTED_KEY], True)

    @pytest.mark.asyncio
    async def test_streaming_skips_tool_call_frames_without_name_or_arguments(self):
        """A tool_calls entry with neither name nor arguments yields no frame."""
        agent = _make_agent("agent_stream_tool_call_empty")
        frames = []

        class _CaptureSession(_FakeSession):
            async def write_stream(self, frame):
                frames.append(frame)

        async def streaming_chunks(*args, **kwargs):
            yield AssistantMessageChunk(
                tool_calls=[ToolCall(id="call_1", type="function", name="", arguments="")],
                finish_reason="null",
            )
            yield AssistantMessageChunk(content="done", finish_reason="stop")

        ctx = AgentCallbackContext(
            agent=agent,
            session=_CaptureSession(),
            context=_FakeContext(),
            inputs=ModelCallInputs(messages=[], tools=[]),
            extra={"_streaming": True},
        )

        with patch(
            "openjiuwen.core.foundation.llm.model.Model.stream",
            side_effect=streaming_chunks,
        ):
            await agent._railed_model_call(ctx)

        self.assertEqual([f.type for f in frames], ["llm_output"])
        self.assertEqual(frames[0].index, 0)

    @pytest.mark.asyncio
    async def test_streaming_tool_calls_only_does_not_mark_visible_output_emitted(self):
        """Pure tool_calls streams must keep MODEL_VISIBLE_OUTPUT_EMITTED_KEY False for retries."""
        agent = _make_agent("agent_stream_tool_calls_only")
        frames = []

        class _CaptureSession(_FakeSession):
            async def write_stream(self, frame):
                frames.append(frame)

        async def streaming_chunks(*args, **kwargs):
            yield AssistantMessageChunk(
                tool_calls=[
                    ToolCall(id="call_1", type="function", name="write_file", arguments='{"path": ')
                ],
                finish_reason="null",
            )
            yield AssistantMessageChunk(
                tool_calls=[
                    ToolCall(id="call_1", type="function", name="", arguments='"a.txt"}')
                ],
                finish_reason="tool_calls",
            )

        ctx = AgentCallbackContext(
            agent=agent,
            session=_CaptureSession(),
            context=_FakeContext(),
            inputs=ModelCallInputs(messages=[], tools=[]),
            extra={"_streaming": True},
        )

        with patch(
            "openjiuwen.core.foundation.llm.model.Model.stream",
            side_effect=streaming_chunks,
        ):
            result = await agent._railed_model_call(ctx)

        self.assertEqual([f.type for f in frames], ["llm_output", "llm_output"])
        self.assertEqual([f.index for f in frames], [0, 1])
        self.assertEqual(result.tool_calls[0].name, "write_file")
        self.assertEqual(result.tool_calls[0].arguments, '{"path": "a.txt"}')
        self.assertFalse(ctx.extra[MODEL_VISIBLE_OUTPUT_EMITTED_KEY])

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


if __name__ == "__main__":
    pytest.main([__file__, "-v", "-s"])
