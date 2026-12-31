# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from __future__ import annotations

import asyncio
import json
from unittest.mock import MagicMock

import httpx
import pytest

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import BaseError, build_error
from openjiuwen.core.foundation.llm import (
    AssistantMessageChunk,
    LLMApiMode,
    Model,
    ModelClientConfig,
    ModelRequestConfig,
)
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.foundation.llm.utils.responses_transport import OpenAIAccountResponsesTransport
from openjiuwen.core.foundation.llm.utils.responses_utils import ResponsesStreamInterruptedError
from openjiuwen.core.single_agent import AgentCard, ReActAgent, ReActAgentConfig
from openjiuwen.core.single_agent.rail.base import (
    MODEL_VISIBLE_OUTPUT_EMITTED_KEY,
    AgentCallbackContext,
)
from openjiuwen.harness.rails.model_anomaly_detection_rail import ModelAnomalyDetectionRail

_DEFAULT_ABC_REPEAT_COUNT = 54


def _make_ctx(agent=None):
    if agent is None:
        agent = MagicMock()
    return AgentCallbackContext(agent=agent, extra={})


def _make_agent() -> ReActAgent:
    return ReActAgent(card=AgentCard(description="anomaly detection rail test")).configure(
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
        self.last_messages = None

    async def invoke(self, **kwargs):
        raise NotImplementedError

    async def stream(self, **kwargs):
        self.call_count += 1
        self.last_messages = kwargs.get("messages")
        if self.mode in {"loop", "loop_exhausted"} and (self.mode == "loop_exhausted" or self.call_count == 1):
            for _ in range(_DEFAULT_ABC_REPEAT_COUNT):
                yield AssistantMessageChunk(reasoning_content="abc")
            return
        if self.mode in {"timeout", "timeout_exhausted"} and (self.mode == "timeout_exhausted" or self.call_count == 1):
            raise build_error(
                StatusCode.MODEL_CALL_FAILED,
                error_msg="LLM stream timeout: stream frame timeout: stage=idle_chunk",
            )
        if self.mode == "rate_limit" and self.call_count == 1:
            raise _wrapped_status_error(429, "too many requests")
        if self.mode == "rate_limit_after_text" and self.call_count == 1:
            yield AssistantMessageChunk(content="partial")
            raise _wrapped_status_error(429, "too many requests")
        if self.mode == "server_error_after_tool_calls" and self.call_count == 1:
            yield AssistantMessageChunk(
                tool_calls=[
                    ToolCall(
                        id="call_failed",
                        type="function",
                        name="write_file",
                        arguments='{"path": ',
                    )
                ]
            )
            raise _wrapped_status_error(503, "service unavailable")
        yield AssistantMessageChunk(content="recovered")


class _ProviderError(Exception):
    def __init__(self, status_code, message, headers=None):
        super().__init__(message)
        self.status_code = status_code
        self.headers = headers or {}


def _wrapped_status_error(status_code, message, headers=None, details=None):
    cause = _ProviderError(status_code, message, headers)
    return build_error(
        StatusCode.MODEL_CALL_FAILED,
        error_msg=message,
        cause=cause,
        details=details,
    )


@pytest.mark.asyncio
async def test_short_repeated_stream_output_below_total_threshold_is_ignored():
    rail = ModelAnomalyDetectionRail()
    ctx = _make_ctx()

    await rail.before_model_call(ctx)

    for _ in range(6):
        await rail.inspect_stream_chunk(ctx, AssistantMessageChunk(reasoning_content="abc"))


@pytest.mark.asyncio
async def test_repeated_stream_output_raises_model_error():
    rail = ModelAnomalyDetectionRail()
    ctx = _make_ctx()

    await rail.before_model_call(ctx)

    for _ in range(_DEFAULT_ABC_REPEAT_COUNT - 1):
        await rail.inspect_stream_chunk(ctx, AssistantMessageChunk(reasoning_content="abc"))

    with pytest.raises(BaseError) as exc_info:
        await rail.inspect_stream_chunk(ctx, AssistantMessageChunk(reasoning_content="abc"))

    message = str(exc_info.value)
    diagnostic = getattr(exc_info.value, "_template_message", "")
    assert "检测到模型重复输出，已停止重试。" in message
    assert "LLM repeated stream output detected" in diagnostic
    assert "field=reasoning_content" in diagnostic
    assert f"repeat_count={_DEFAULT_ABC_REPEAT_COUNT}" in diagnostic


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ui_language, expected",
    [
        (None, "检测到模型重复输出，已停止重试。"),
        ("en-GB", "Detected repeated model output; retries have stopped."),
    ],
)
async def test_single_char_repetition_raises_model_error(ui_language, expected):
    rail = ModelAnomalyDetectionRail()
    rail.set_ui_language(ui_language)
    ctx = _make_ctx()

    await rail.before_model_call(ctx)
    await rail.inspect_stream_chunk(ctx, AssistantMessageChunk(content="a" * 99))

    with pytest.raises(BaseError) as exc_info:
        await rail.inspect_stream_chunk(ctx, AssistantMessageChunk(content="a"))

    message = str(exc_info.value)
    diagnostic = getattr(exc_info.value, "_template_message", "")
    assert expected in message
    assert "LLM repeated stream output detected" in diagnostic
    assert "field=content" in diagnostic
    assert "repeat_count=100" in diagnostic


@pytest.mark.asyncio
async def test_repeat_exception_retries_twice_then_resets():
    rail = ModelAnomalyDetectionRail(max_retries=2, backoff_seconds=[0.5, 1.0, 2.0])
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
async def test_localized_repeat_exception_still_retries():
    rail = ModelAnomalyDetectionRail(
        max_retries=1,
        backoff_seconds=[0.0],
        ui_language="en",
    )
    ctx = _make_ctx()
    ctx.request_retry = MagicMock()
    ctx.exception = build_error(
        StatusCode.MODEL_CALL_FAILED,
        msg="model call failed, reason: Detected repeated model output; retries have stopped.",
        error_msg="LLM repeated stream output detected: field=content",
    )

    await rail.on_model_exception(ctx)

    ctx.request_retry.assert_called_once_with(delay_seconds=0.0)


@pytest.mark.asyncio
async def test_backoff_delay_follows_schedule_and_clamps():
    rail = ModelAnomalyDetectionRail(backoff_seconds=[0.5, 1.0, 2.0])
    assert rail.backoff_delay(0) == 0.5
    assert rail.backoff_delay(1) == 1.0
    assert rail.backoff_delay(2) == 2.0
    # Indices beyond the schedule clamp to the last entry.
    assert rail.backoff_delay(5) == 2.0

    # Default schedule matches the documented (0.5, 1.0, 2.0).
    default_rail = ModelAnomalyDetectionRail()
    assert [default_rail.backoff_delay(i) for i in range(3)] == [0.5, 1.0, 2.0]


@pytest.mark.asyncio
async def test_stream_timeout_exception_retries_twice_then_resets():
    rail = ModelAnomalyDetectionRail(max_retries=2, backoff_seconds=[0.5, 1.0, 2.0])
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
async def test_before_invoke_resets_retry_counters():
    rail = ModelAnomalyDetectionRail()
    rail.repeat_retry_count = 1
    rail.stream_timeout_retry_count = 1
    rail.transient_retry_count = 2

    await rail.before_invoke(_make_ctx())

    assert rail.repeat_retry_count == 0
    assert rail.stream_timeout_retry_count == 0
    assert rail.transient_retry_count == 0


@pytest.mark.asyncio
async def test_rail_retries_repeated_stream_output_in_agent_streaming_path():
    agent = _make_agent()
    rail = ModelAnomalyDetectionRail(max_retries=2, backoff_seconds=[0.0])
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
    rail = ModelAnomalyDetectionRail(max_retries=2, backoff_seconds=[0.0])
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
    rail = ModelAnomalyDetectionRail(max_retries=2, backoff_seconds=[0.0])
    await agent.register_rail(rail)
    model = _RetryStreamModel("loop_exhausted")
    agent.set_llm(model)

    with pytest.raises(BaseError) as exc_info:
        await agent.invoke({"query": "loop always"}, _streaming=True)

    diagnostic = getattr(exc_info.value, "_template_message", str(exc_info.value))
    assert "LLM repeated stream output detected" in diagnostic
    assert "检测到模型重复输出，已停止重试。" in str(exc_info.value)
    assert model.call_count == 3


@pytest.mark.asyncio
async def test_rail_propagates_stream_timeout_after_retry_exhaustion():
    agent = _make_agent()
    rail = ModelAnomalyDetectionRail(max_retries=2, backoff_seconds=[0.0])
    await agent.register_rail(rail)
    model = _RetryStreamModel("timeout_exhausted")
    agent.set_llm(model)

    with pytest.raises(BaseError) as exc_info:
        await agent.invoke({"query": "timeout always"}, _streaming=True)

    assert "LLM stream timeout" in str(exc_info.value)
    assert model.call_count == 3


def _retry_ctx(extra=None):
    ctx = _make_ctx()
    ctx.request_retry = MagicMock()
    if extra:
        ctx.extra.update(extra)
    return ctx


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [408, 409, 429, 503])
async def test_transient_status_requests_retry(status_code):
    rail = ModelAnomalyDetectionRail()
    ctx = _retry_ctx()
    ctx.exception = _wrapped_status_error(status_code, "provider failed")

    await rail.on_model_exception(ctx)

    ctx.request_retry.assert_called_once_with(delay_seconds=2.0)
    assert rail.transient_retry_count == 1
    assert rail.repeat_retry_count == 0


@pytest.mark.asyncio
async def test_transient_retries_use_exponential_base_then_reset():
    rail = ModelAnomalyDetectionRail()
    ctx = _retry_ctx()
    ctx.exception = _wrapped_status_error(429, "too many requests")

    for _ in range(4):
        await rail.on_model_exception(ctx)

    assert [call.kwargs["delay_seconds"] for call in ctx.request_retry.call_args_list] == [2.0, 4.0, 8.0]
    assert rail.transient_retry_count == 0
    assert rail.repeat_retry_count == 0


@pytest.mark.asyncio
async def test_transient_retry_count_and_base_are_configurable():
    rail = ModelAnomalyDetectionRail(transient_max_retries=1, transient_base_delay_seconds=3.0)
    ctx = _retry_ctx()
    ctx.exception = _wrapped_status_error(429, "too many requests")

    await rail.on_model_exception(ctx)
    await rail.on_model_exception(ctx)

    ctx.request_retry.assert_called_once_with(delay_seconds=3.0)
    assert rail.transient_retry_count == 0


@pytest.mark.asyncio
async def test_provider_code_in_details_is_retryable():
    rail = ModelAnomalyDetectionRail()
    ctx = _retry_ctx()
    ctx.exception = build_error(
        StatusCode.MODEL_CALL_FAILED,
        error_msg="provider response error: code=429",
        details={"provider_code": 429},
    )

    await rail.on_model_exception(ctx)

    ctx.request_retry.assert_called_once_with(delay_seconds=2.0)


@pytest.mark.asyncio
async def test_connection_error_without_status_is_retryable():
    rail = ModelAnomalyDetectionRail()
    ctx = _retry_ctx()
    ctx.exception = build_error(
        StatusCode.MODEL_CALL_FAILED,
        error_msg="connection reset",
        cause=ConnectionError("connection reset"),
    )

    await rail.on_model_exception(ctx)

    ctx.request_retry.assert_called_once_with(delay_seconds=2.0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "message"),
    [
        (400, "bad request"),
        (401, "unauthorized"),
        (402, "payment required"),
        (429, "insufficient_quota"),
        (429, "Insufficient Balance"),
        (400, "maximum context length exceeded"),
    ],
)
async def test_non_retryable_provider_failures_do_not_retry(status_code, message):
    rail = ModelAnomalyDetectionRail()
    ctx = _retry_ctx()
    ctx.exception = _wrapped_status_error(status_code, message)

    await rail.on_model_exception(ctx)

    ctx.request_retry.assert_not_called()
    assert rail.transient_retry_count == 0


@pytest.mark.asyncio
async def test_x_should_retry_false_blocks_429():
    rail = ModelAnomalyDetectionRail()
    ctx = _retry_ctx()
    ctx.exception = _wrapped_status_error(
        429,
        "too many requests",
        headers={"x-should-retry": "false"},
    )

    await rail.on_model_exception(ctx)

    ctx.request_retry.assert_not_called()


@pytest.mark.asyncio
async def test_retry_after_header_overrides_exponential_delay():
    rail = ModelAnomalyDetectionRail()
    ctx = _retry_ctx()
    ctx.exception = _wrapped_status_error(
        429,
        "too many requests",
        headers={"Retry-After": "5"},
    )

    await rail.on_model_exception(ctx)

    ctx.request_retry.assert_called_once_with(delay_seconds=5.0)


@pytest.mark.asyncio
async def test_retry_after_ms_is_converted_to_seconds():
    rail = ModelAnomalyDetectionRail()
    ctx = _retry_ctx()
    ctx.exception = _wrapped_status_error(
        429,
        "too many requests",
        headers={"retry-after-ms": "1500"},
    )

    await rail.on_model_exception(ctx)

    ctx.request_retry.assert_called_once_with(delay_seconds=1.5)


@pytest.mark.asyncio
async def test_retry_after_above_cap_does_not_retry():
    rail = ModelAnomalyDetectionRail()
    ctx = _retry_ctx()
    ctx.exception = _wrapped_status_error(
        429,
        "too many requests",
        headers={"Retry-After": "90"},
    )

    await rail.on_model_exception(ctx)

    ctx.request_retry.assert_not_called()
    assert rail.transient_retry_count == 0


@pytest.mark.asyncio
async def test_visible_output_blocks_transient_retry():
    rail = ModelAnomalyDetectionRail()
    ctx = _retry_ctx(extra={MODEL_VISIBLE_OUTPUT_EMITTED_KEY: True})
    ctx.exception = _wrapped_status_error(429, "too many requests")

    await rail.on_model_exception(ctx)

    ctx.request_retry.assert_not_called()


@pytest.mark.asyncio
async def test_rail_retries_rate_limit_before_visible_output():
    agent = _make_agent()
    rail = ModelAnomalyDetectionRail(transient_base_delay_seconds=0.0)
    await agent.register_rail(rail)
    model = _RetryStreamModel("rate_limit")
    agent.set_llm(model)

    result = await agent.invoke({"query": "rate limit once"}, _streaming=True)

    assert result["output"] == "recovered"
    assert model.call_count == 2


@pytest.mark.asyncio
async def test_rail_does_not_retry_rate_limit_after_visible_output():
    agent = _make_agent()
    rail = ModelAnomalyDetectionRail(transient_base_delay_seconds=0.0)
    await agent.register_rail(rail)
    model = _RetryStreamModel("rate_limit_after_text")
    agent.set_llm(model)

    with pytest.raises(BaseError):
        await agent.invoke({"query": "rate limit after text"}, _streaming=True)

    assert model.call_count == 1


@pytest.mark.asyncio
async def test_rail_retries_transient_failure_after_tool_call_deltas():
    agent = _make_agent()
    rail = ModelAnomalyDetectionRail(transient_base_delay_seconds=0.0)
    await agent.register_rail(rail)
    model = _RetryStreamModel("server_error_after_tool_calls")
    agent.set_llm(model)

    result = await agent.invoke({"query": "503 after tool call delta"}, _streaming=True)

    assert result["output"] == "recovered"
    assert model.call_count == 2


# Responses streams that break raise ResponsesStreamInterruptedError. This rail retries it from the start,
# whatever was shown: nothing, reasoning, tool-call arguments or answer text. The agent tells callers to
# drop the partial answer, and the partial answer is never stored. A cancelled stream is never retried.
_RESPONSES_TEXT = 'event: response.output_text.delta\ndata: {"delta": "%s"}\n\n'
_RESPONSES_COMPLETED = 'event: response.completed\ndata: {"response": {"status": "completed"}}\n\n'
_RESPONSES_CANCELLED = 'event: response.cancelled\ndata: {"response": {"status": "cancelled"}}\n\n'
_RESPONSES_REASONING = (
    'event: response.reasoning_summary_text.delta\n'
    'data: {"item_id": "rs_1", "output_index": 0, "summary_index": 0, "delta": "Thinking about it."}\n\n'
)
_RESPONSES_TOOL_ARGUMENTS = (
    'event: response.output_item.added\n'
    'data: {"item": {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "write", "arguments": ""}}\n\n'
    'event: response.function_call_arguments.delta\ndata: {"item_id": "fc_1", "delta": "{\\"path\\":"}\n\n'
)


class _DroppedBody(httpx.AsyncByteStream):
    def __init__(self, body: str):
        self._body = body.encode()

    async def __aiter__(self):
        yield self._body
        raise httpx.ReadError("connection reset by peer")


def _responses_model(monkeypatch, first_body: str, *, drop: bool) -> tuple[Model, list]:
    """A Responses-mode model whose first reply is ``first_body``; later replies answer "recovered"."""
    requests = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        headers = {"content-type": "text/event-stream"}
        if len(requests) == 1 and drop:
            return httpx.Response(200, stream=_DroppedBody(first_body), headers=headers)
        body = first_body if len(requests) == 1 else _RESPONSES_TEXT % "recovered" + _RESPONSES_COMPLETED
        return httpx.Response(200, content=body.encode(), headers=headers)

    monkeypatch.setattr(
        OpenAIAccountResponsesTransport,
        "_make_client",
        lambda _: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    model = Model(
        model_client_config=ModelClientConfig(
            client_provider="OpenAI",
            api_mode=LLMApiMode.Responses,
            api_key="sk-test",
            api_base="https://mock.local/v1",
            verify_ssl=False,
        ),
        model_config=ModelRequestConfig(model="mock-model"),
    )
    return model, requests


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first_body", "drop"),
    [
        ("", True),
        (_RESPONSES_TOOL_ARGUMENTS, True),
        (_RESPONSES_TOOL_ARGUMENTS, False),
        (_RESPONSES_REASONING, True),
        (_RESPONSES_REASONING, False),
        (_RESPONSES_REASONING + _RESPONSES_TOOL_ARGUMENTS, True),
        (_RESPONSES_REASONING + _RESPONSES_TOOL_ARGUMENTS, False),
        (_RESPONSES_TEXT % "partial", True),
        (_RESPONSES_TEXT % "partial", False),
        (_RESPONSES_REASONING + _RESPONSES_TEXT % "partial", True),
    ],
    ids=[
        "dropped_before_output",
        "dropped_in_tool_arguments",
        "no_closing_event_in_tool_arguments",
        "dropped_after_reasoning",
        "no_closing_event_after_reasoning",
        "dropped_in_tool_arguments_after_reasoning",
        "no_closing_event_in_tool_arguments_after_reasoning",
        "dropped_after_text",
        "no_closing_event_after_text",
        "dropped_after_reasoning_and_text",
    ],
)
async def test_rail_retries_a_broken_responses_stream_whatever_it_showed(monkeypatch, first_body, drop):
    agent = _make_agent()
    await agent.register_rail(ModelAnomalyDetectionRail(backoff_seconds=[0.0]))
    model, requests = _responses_model(monkeypatch, first_body, drop=drop)
    agent.set_llm(model)

    result = await agent.invoke({"query": "broken stream"}, _streaming=True)

    assert result["output"] == "recovered"
    assert len(requests) == 2
    # Neither the half-written tool call nor the partial text was run or kept in the conversation.
    retried_input = json.loads(requests[1].content)["input"]
    assert [item.get("role") for item in retried_input] == ["user"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first_body", "drop"),
    [
        (_RESPONSES_CANCELLED, False),
        (_RESPONSES_REASONING + _RESPONSES_CANCELLED, False),
    ],
    ids=[
        "cancelled",
        "cancelled_after_reasoning",
    ],
)
async def test_rail_does_not_retry_a_cancelled_responses_stream(monkeypatch, first_body, drop):
    agent = _make_agent()
    await agent.register_rail(ModelAnomalyDetectionRail(transient_base_delay_seconds=0.0, backoff_seconds=[0.0]))
    model, requests = _responses_model(monkeypatch, first_body, drop=drop)
    agent.set_llm(model)

    with pytest.raises(BaseError):
        await agent.invoke({"query": "broken stream"}, _streaming=True)

    assert len(requests) == 1


_ANSWER_BODY = _RESPONSES_TEXT % "recovered" + _RESPONSES_COMPLETED


def _sse(event_type: str, **data) -> str:
    return f"event: {event_type}\ndata: {json.dumps(data)}\n\n"


_CALL_ITEM = {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "write", "arguments": "{}"}
_TOOL_CALL_BODY = (
    _sse("response.output_item.added", output_index=0, item={**_CALL_ITEM, "arguments": ""})
    + _sse("response.function_call_arguments.delta", item_id="fc_1", output_index=0, delta="{}")
    + _sse("response.output_item.done", output_index=0, item=_CALL_ITEM)
    + _RESPONSES_COMPLETED
)


def _scripted_responses(monkeypatch, replies: list[tuple[str, bool]]) -> tuple[Model, list]:
    """A Responses-mode model answering request N with ``replies[N]`` (body, drop); the last one repeats."""
    model, requests = _responses_model(monkeypatch, "", drop=False)

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        body, drop = replies[min(len(requests), len(replies)) - 1]
        headers = {"content-type": "text/event-stream"}
        if drop:
            return httpx.Response(200, stream=_DroppedBody(body), headers=headers)
        return httpx.Response(200, content=body.encode(), headers=headers)

    monkeypatch.setattr(
        OpenAIAccountResponsesTransport,
        "_make_client",
        lambda _: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    return model, requests


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("max_retries", "drops", "expected_requests"),
    [(2, 1, 2), (2, 2, 3), (2, 3, 3), (1, 2, 2), (0, 1, 1)],
    ids=["drop_once", "drop_twice", "drop_always", "limit_one", "limit_zero"],
)
async def test_broken_stream_is_retried_up_to_its_own_limit(monkeypatch, max_retries, drops, expected_requests):
    agent = _make_agent()
    rail = ModelAnomalyDetectionRail(stream_interrupt_max_retries=max_retries, backoff_seconds=[0.0])
    await agent.register_rail(rail)
    replies = [(_RESPONSES_TEXT % "partial", True)] * drops + [(_ANSWER_BODY, False)]
    model, requests = _scripted_responses(monkeypatch, replies)
    agent.set_llm(model)

    if drops <= max_retries:
        result = await agent.invoke({"query": "broken stream"}, _streaming=True)
        assert result["output"] == "recovered"
    else:
        with pytest.raises(BaseError, match="lost or timed out"):
            await agent.invoke({"query": "broken stream"}, _streaming=True)
    assert len(requests) == expected_requests
    # Other failures keep their own budget.
    assert rail.transient_retry_count == 0


@pytest.mark.asyncio
async def test_each_model_call_gets_its_own_broken_stream_retries(monkeypatch):
    agent = _make_agent()
    await agent.register_rail(ModelAnomalyDetectionRail(stream_interrupt_max_retries=1, backoff_seconds=[0.0]))
    replies = [
        (_RESPONSES_TEXT % "partial", True),
        (_TOOL_CALL_BODY, False),
        (_RESPONSES_TEXT % "partial", True),
        (_ANSWER_BODY, False),
    ]
    model, requests = _scripted_responses(monkeypatch, replies)
    agent.set_llm(model)

    result = await agent.invoke({"query": "two model calls"}, _streaming=True)

    assert result["output"] == "recovered"
    assert len(requests) == 4


@pytest.mark.asyncio
async def test_each_session_keeps_its_own_broken_stream_retries(monkeypatch):
    """Session B's model call starts while session A retries a broken stream; A's count stays."""
    agent = _make_agent()
    await agent.register_rail(ModelAnomalyDetectionRail(stream_interrupt_max_retries=1, backoff_seconds=[0.0]))
    model, _ = _responses_model(monkeypatch, "", drop=False)
    a_retries, b_asks = asyncio.Event(), asyncio.Event()
    a_requests = []

    async def handler(request: httpx.Request) -> httpx.Response:
        headers = {"content-type": "text/event-stream"}
        if "session B" in request.content.decode():
            b_asks.set()
            return httpx.Response(200, content=_ANSWER_BODY.encode(), headers=headers)
        a_requests.append(request)
        if len(a_requests) == 2:
            # A's retry breaks too, once B's model call has started.
            a_retries.set()
            await asyncio.wait_for(b_asks.wait(), timeout=5)
        if len(a_requests) <= 2:
            return httpx.Response(200, stream=_DroppedBody(_RESPONSES_TEXT % "partial"), headers=headers)
        return httpx.Response(200, content=_ANSWER_BODY.encode(), headers=headers)

    monkeypatch.setattr(
        OpenAIAccountResponsesTransport,
        "_make_client",
        lambda _: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    agent.set_llm(model)

    async def session_b() -> dict:
        await a_retries.wait()
        return await agent.invoke({"query": "session B", "conversation_id": "b"}, _streaming=True)

    b_result = asyncio.create_task(session_b())
    with pytest.raises(BaseError, match="lost or timed out"):
        await agent.invoke({"query": "session A", "conversation_id": "a"}, _streaming=True)

    assert (await b_result)["output"] == "recovered"
    # A's model call got its one retry, no more.
    assert len(a_requests) == 2


def _broken_stream_error(message="Responses stream connection was lost.", details=None):
    cause = ResponsesStreamInterruptedError(message, reason=ResponsesStreamInterruptedError.CONNECTION_LOST)
    return build_error(StatusCode.MODEL_CALL_FAILED, error_msg=message, cause=cause, details=details)


@pytest.mark.asyncio
async def test_broken_stream_is_retried_after_output_was_shown():
    """Pins the default backoff: 0.5 s before the first retry, with output already shown
    (when the transient rule would not retry). The end-to-end cases above cover the retry."""
    rail = ModelAnomalyDetectionRail()
    ctx = _retry_ctx(extra={MODEL_VISIBLE_OUTPUT_EMITTED_KEY: True})
    ctx.exception = _broken_stream_error()

    await rail.on_model_exception(ctx)

    ctx.request_retry.assert_called_once_with(delay_seconds=0.5)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("message", "details"),
    [
        ("Responses stream connection was lost.", {"should_retry": False}),
        ("Responses stream ended: maximum context length reached.", None),
    ],
    ids=["dont_retry_marker", "context_length"],
)
async def test_broken_stream_with_a_dont_retry_sign_is_not_retried(message, details):
    rail = ModelAnomalyDetectionRail()
    ctx = _retry_ctx()
    ctx.exception = _broken_stream_error(message, details)

    await rail.on_model_exception(ctx)

    ctx.request_retry.assert_not_called()


def test_stream_interrupt_max_retries_must_not_be_negative():
    with pytest.raises(ValueError, match="stream_interrupt_max_retries"):
        ModelAnomalyDetectionRail(stream_interrupt_max_retries=-1)
