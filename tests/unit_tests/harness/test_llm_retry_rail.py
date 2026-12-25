# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from __future__ import annotations

from unittest.mock import MagicMock

import h11
import httpx
import pytest

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import BaseError, build_error
from openjiuwen.core.foundation.llm import AssistantMessageChunk, ModelClientConfig, ModelRequestConfig
from openjiuwen.core.single_agent import AgentCard, ReActAgent, ReActAgentConfig
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
from openjiuwen.harness.rails.llm_retry_rail import LLMRetryRail


_DEFAULT_ABC_REPEAT_COUNT = 54


def _make_ctx(agent=None):
    if agent is None:
        agent = MagicMock()
    return AgentCallbackContext(agent=agent, extra={})


def _make_agent() -> ReActAgent:
    return ReActAgent(card=AgentCard(description="retry rail test")).configure(
        ReActAgentConfig(
            model_config_obj=ModelRequestConfig(model="mock-model"),
            model_client_config=ModelClientConfig(
                client_provider="OpenAI",
                api_key="sk-test",
                api_base="https://mock.local/v1",
                verify_ssl=False,
            ),
            prompt_template=[{"role": "system", "content": "You are a test assistant."}],
        )
    )


class _RetryStreamModel:
    def __init__(self, mode: str):
        self.mode = mode
        self.call_count = 0

    async def invoke(self, **kwargs):
        raise NotImplementedError

    async def stream(self, **kwargs):
        self.call_count += 1
        if self.mode in {"loop", "loop_exhausted"} and (self.mode == "loop_exhausted" or self.call_count == 1):
            for _ in range(_DEFAULT_ABC_REPEAT_COUNT):
                yield AssistantMessageChunk(reasoning_content="abc")
            return
        if self.mode in {"timeout", "timeout_exhausted"} and (self.mode == "timeout_exhausted" or self.call_count == 1):
            raise build_error(
                StatusCode.MODEL_CALL_FAILED,
                error_msg="LLM stream timeout: stream frame timeout: stage=idle_chunk",
            )
        yield AssistantMessageChunk(content="recovered")


@pytest.mark.asyncio
async def test_short_repeated_stream_output_below_total_threshold_is_ignored():
    rail = LLMRetryRail()
    ctx = _make_ctx()

    await rail.before_model_call(ctx)

    for _ in range(6):
        await rail.inspect_stream_chunk(ctx, AssistantMessageChunk(reasoning_content="abc"))


@pytest.mark.asyncio
async def test_repeated_stream_output_raises_model_error():
    rail = LLMRetryRail()
    ctx = _make_ctx()

    await rail.before_model_call(ctx)

    for _ in range(_DEFAULT_ABC_REPEAT_COUNT - 1):
        await rail.inspect_stream_chunk(ctx, AssistantMessageChunk(reasoning_content="abc"))

    with pytest.raises(BaseError) as exc_info:
        await rail.inspect_stream_chunk(ctx, AssistantMessageChunk(reasoning_content="abc"))

    message = str(exc_info.value)
    assert "LLM repeated stream output detected" in message
    assert "field=reasoning_content" in message
    assert f"repeat_count={_DEFAULT_ABC_REPEAT_COUNT}" in message
    assert exc_info.value.details["code"] == "model_repeated_output"


@pytest.mark.asyncio
async def test_single_char_repetition_raises_model_error():
    rail = LLMRetryRail()
    ctx = _make_ctx()

    await rail.before_model_call(ctx)
    await rail.inspect_stream_chunk(ctx, AssistantMessageChunk(content="a" * 99))

    with pytest.raises(BaseError) as exc_info:
        await rail.inspect_stream_chunk(ctx, AssistantMessageChunk(content="a"))

    message = str(exc_info.value)
    assert "LLM repeated stream output detected" in message
    assert "field=content" in message
    assert "repeat_count=100" in message


@pytest.mark.asyncio
async def test_repeat_exception_retries_twice_then_resets():
    rail = LLMRetryRail(max_retries=2, backoff_seconds=[0.5, 1.0, 2.0])
    ctx = _make_ctx()
    ctx.request_retry = MagicMock()
    ctx.exception = build_error(
        StatusCode.MODEL_CALL_FAILED,
        error_msg="LLM repeated stream output detected: field=content",
    )

    await rail.on_model_exception(ctx)
    await rail.on_model_exception(ctx)
    await rail.on_model_exception(ctx)

    assert ctx.request_retry.call_count == 2
    # Backoff applied before each retry (exact schedule).
    assert [call.kwargs["delay_seconds"] for call in ctx.request_retry.call_args_list] == [0.5, 1.0]
    assert rail.repeat_retry_count == 0


@pytest.mark.asyncio
async def test_backoff_delay_follows_schedule_and_clamps():
    rail = LLMRetryRail(backoff_seconds=[0.5, 1.0, 2.0])
    assert rail.backoff_delay(0) == 0.5
    assert rail.backoff_delay(1) == 1.0
    assert rail.backoff_delay(2) == 2.0
    # Indices beyond the schedule clamp to the last entry.
    assert rail.backoff_delay(5) == 2.0

    # Default schedule matches the documented (0.5, 1.0, 2.0).
    default_rail = LLMRetryRail()
    assert [default_rail.backoff_delay(i) for i in range(3)] == [0.5, 1.0, 2.0]


@pytest.mark.asyncio
async def test_stream_timeout_exception_retries_twice_then_resets():
    rail = LLMRetryRail(max_retries=2, backoff_seconds=[0.5, 1.0, 2.0])
    ctx = _make_ctx()
    ctx.request_retry = MagicMock()
    ctx.exception = build_error(
        StatusCode.MODEL_CALL_FAILED,
        error_msg="LLM stream timeout: stream frame timeout: stage=idle_chunk",
    )

    await rail.on_model_exception(ctx)
    await rail.on_model_exception(ctx)
    await rail.on_model_exception(ctx)

    assert ctx.request_retry.call_count == 2
    assert [call.kwargs["delay_seconds"] for call in ctx.request_retry.call_args_list] == [0.5, 1.0]
    assert rail.stream_timeout_retry_count == 0


@pytest.mark.asyncio
async def test_completed_model_call_restores_retry_budget():
    rail = LLMRetryRail(max_retries=2, backoff_seconds=[0.0])
    ctx = _make_ctx()
    ctx.request_retry = MagicMock()
    timeout = build_error(
        StatusCode.MODEL_CALL_FAILED,
        error_msg="LLM stream timeout: stream frame timeout: stage=idle_chunk",
    )

    for _ in range(3):
        ctx.exception = timeout
        await rail.on_model_exception(ctx)
        ctx.exception = None
        await rail.after_model_call(ctx)

    assert ctx.request_retry.call_count == 3
    assert rail.stream_timeout_retry_count == 0


@pytest.mark.asyncio
async def test_failed_model_call_keeps_retry_budget_consumed():
    rail = LLMRetryRail(max_retries=2, backoff_seconds=[0.0])
    ctx = _make_ctx()
    ctx.request_retry = MagicMock()
    ctx.exception = build_error(
        StatusCode.MODEL_CALL_FAILED,
        error_msg="LLM stream timeout: stream frame timeout: stage=idle_chunk",
    )

    await rail.on_model_exception(ctx)
    await rail.after_model_call(ctx)

    assert rail.stream_timeout_retry_count == 1


@pytest.mark.asyncio
async def test_before_invoke_resets_retry_counters():
    rail = LLMRetryRail()
    rail.repeat_retry_count = 1
    rail.stream_timeout_retry_count = 1

    await rail.before_invoke(_make_ctx())

    assert rail.repeat_retry_count == 0
    assert rail.stream_timeout_retry_count == 0
    assert rail.transient_invoke_retry_count == 0


@pytest.mark.asyncio
async def test_transient_invoke_exception_retries_twice_then_resets():
    rail = LLMRetryRail(max_retries=2, backoff_seconds=[0.5, 1.0, 2.0])
    ctx = _make_ctx()
    ctx.request_retry = MagicMock()
    ctx.exception = RuntimeError("Connection error.")

    await rail.on_model_exception(ctx)
    await rail.on_model_exception(ctx)
    await rail.on_model_exception(ctx)

    assert ctx.request_retry.call_count == 2
    assert [call.kwargs["delay_seconds"] for call in ctx.request_retry.call_args_list] == [0.5, 1.0]
    assert rail.transient_invoke_retry_count == 0


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("Connection error.", True),
        ("Request timed out.", True),
        ("Too many requests", False),
        ("maximum context length is 128000", False),
        # Regression (OA.05000010, 2026-12-16): the gateway closes the chunked
        # stream mid-body on long thinking turns; the wording must classify as
        # transient so the call is retried instead of aborting the whole round.
        (
            "openAI API async stream error: RemoteProtocolError: peer closed connection "
            "without sending complete message body (incomplete chunked read)",
            True,
        ),
        ("incomplete chunked read", True),
        # Non-retryable precedence holds even when transport wording co-occurs.
        ("rate limit exceeded: peer closed connection", False),
        ("error code: 429; incomplete chunked read", False),
    ],
)
def test_is_transient_invoke_exception(message, expected):
    assert LLMRetryRail._is_transient_invoke_exception(RuntimeError(message)) is expected


def test_remote_protocol_error_matches_by_type_name():
    """httpx mid-stream disconnect matches via the type marker alone.

    The message half ("stream ended unexpectedly") deliberately carries none of
    the message markers, so this pins the ``remoteprotocolerror`` type entry.
    """
    assert LLMRetryRail._looks_transient_exception(
        httpx.RemoteProtocolError("stream ended unexpectedly")
    ) is True


def test_local_protocol_error_stays_non_retryable():
    """h11 LocalProtocolError is a malformed client request — deterministic.

    The type marker must be the full ``remoteprotocolerror`` name, not the bare
    ``protocolerror`` substring, so this sibling class never becomes retryable.
    """
    assert LLMRetryRail._looks_transient_exception(
        h11.LocalProtocolError("invalid request line")
    ) is False


@pytest.mark.asyncio
async def test_mid_stream_disconnect_wrapped_error_retries_twice_then_resets():
    """Regression: the exact agent-core wrapper from the incident retries."""
    rail = LLMRetryRail(max_retries=2, backoff_seconds=[0.5, 1.0, 2.0])
    ctx = _make_ctx()
    ctx.request_retry = MagicMock()
    wrapped = build_error(
        StatusCode.MODEL_CALL_FAILED,
        error_msg=(
            "openAI API async stream error: RemoteProtocolError: peer closed connection "
            "without sending complete message body (incomplete chunked read)"
        ),
    )
    wrapped.__cause__ = httpx.RemoteProtocolError(
        "peer closed connection without sending complete message body (incomplete chunked read)"
    )
    ctx.exception = wrapped

    await rail.on_model_exception(ctx)
    await rail.on_model_exception(ctx)
    await rail.on_model_exception(ctx)

    assert ctx.request_retry.call_count == 2
    assert [call.kwargs["delay_seconds"] for call in ctx.request_retry.call_args_list] == [0.5, 1.0]
    assert rail.transient_invoke_retry_count == 0


@pytest.mark.asyncio
async def test_transient_invoke_retry_can_be_disabled():
    rail = LLMRetryRail(max_retries=2, retry_transient_invoke_errors=False)
    ctx = _make_ctx()
    ctx.request_retry = MagicMock()
    ctx.exception = RuntimeError("Connection error.")

    await rail.on_model_exception(ctx)

    ctx.request_retry.assert_not_called()


@pytest.mark.asyncio
async def test_rail_retries_repeated_stream_output_in_agent_streaming_path():
    agent = _make_agent()
    rail = LLMRetryRail(max_retries=2, backoff_seconds=[0.0])
    await agent.register_rail(rail)
    model = _RetryStreamModel("loop")
    agent.set_llm(model)

    result = await agent.invoke({"query": "loop once"}, _streaming=True)

    assert result["result_type"] == "answer"
    assert result["output"] == "recovered"
    assert model.call_count == 2


@pytest.mark.asyncio
async def test_rail_retries_stream_timeout_in_agent_streaming_path():
    agent = _make_agent()
    rail = LLMRetryRail(max_retries=2, backoff_seconds=[0.0])
    await agent.register_rail(rail)
    model = _RetryStreamModel("timeout")
    agent.set_llm(model)

    result = await agent.invoke({"query": "timeout once"}, _streaming=True)

    assert result["result_type"] == "answer"
    assert result["output"] == "recovered"
    assert model.call_count == 2


@pytest.mark.asyncio
async def test_rail_propagates_repeated_stream_output_after_retry_exhaustion():
    agent = _make_agent()
    rail = LLMRetryRail(max_retries=2, backoff_seconds=[0.0])
    await agent.register_rail(rail)
    model = _RetryStreamModel("loop_exhausted")
    agent.set_llm(model)

    with pytest.raises(BaseError) as exc_info:
        await agent.invoke({"query": "loop always"}, _streaming=True)

    assert "LLM repeated stream output detected" in str(exc_info.value)
    assert model.call_count == 3


@pytest.mark.asyncio
async def test_rail_propagates_stream_timeout_after_retry_exhaustion():
    agent = _make_agent()
    rail = LLMRetryRail(max_retries=2, backoff_seconds=[0.0])
    await agent.register_rail(rail)
    model = _RetryStreamModel("timeout_exhausted")
    agent.set_llm(model)

    with pytest.raises(BaseError) as exc_info:
        await agent.invoke({"query": "timeout always"}, _streaming=True)

    assert "LLM stream timeout" in str(exc_info.value)
    assert model.call_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("elapsed", [5, None, "unknown"])
async def test_short_or_unknown_first_chunk_wait_keeps_normal_retry_limit(elapsed):
    rail = LLMRetryRail(max_retries=1, backoff_seconds=[1])
    ctx = _make_ctx()
    for expected in (True, False):
        ctx.exception = build_error(
            StatusCode.MODEL_CALL_FAILED, error_msg="LLM stream timeout",
            details=dict(stage="first_chunk", chunk_count=0, elapsed_seconds=elapsed, timeout_seconds=30),
        )
        await rail.on_model_exception(ctx)
        assert bool(ctx.consume_retry_request()) == expected


@pytest.mark.asyncio
async def test_zero_chunk_timeout_react_executes_once():
    agent = _make_agent()
    await agent.register_rail(LLMRetryRail(max_retries=2, backoff_seconds=[0]))

    class SlowModel(_RetryStreamModel):
        async def stream(self, **kwargs):
            self.call_count += 1
            raise build_error(StatusCode.MODEL_CALL_FAILED, error_msg="LLM stream timeout",
                              details=dict(stage="first_chunk", chunk_count=0, model=kwargs["model"],
                                           elapsed_seconds=300, timeout_seconds=300))
            yield

    model = SlowModel("timeout")
    agent.set_llm(model)
    with pytest.raises(BaseError) as error:
        await agent.invoke({"query": "slow"}, _streaming=True)
    assert model.call_count == 1
    assert error.value.details["retry_count"] == 0
