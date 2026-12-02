# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Native reference transport through the real SDK and an in-memory HTTP transport."""

import asyncio
import json
from dataclasses import FrozenInstanceError
from unittest.mock import AsyncMock

import anthropic
import httpx
import pytest
import pytest_asyncio

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.common.logging import llm_logger
from openjiuwen.core.foundation.llm import (
    AssistantMessage, IncompleteReferenceStreamError, Model, ModelClientConfig, ModelRequestConfig,
    ReferenceStreamContract, ReferenceStreamEvent,
)
from openjiuwen.core.runner import Runner
from openjiuwen.core.runner.callback.events import LLMCallEvents


def _event(kind, data):
    return f"event: {kind}\ndata: {json.dumps(dict(type=kind, **data))}\n\n"


def _sse(*, stop="end_turn", terminal=True, usage=None, delta_usage=None, text="answer", thinking="private plan"):
    initial = usage if usage is not None else {
        "input_tokens": 11, "output_tokens": 0, "cache_read_input_tokens": 7, "cache_creation_input_tokens": 3,
    }
    parts = [_event("message_start", {"message": {
        "id": "message-1", "type": "message", "role": "assistant", "model": "provider-alias",
        "content": [], "stop_reason": None, "stop_sequence": None, "usage": initial,
    }})]
    if thinking:
        parts.extend([
            _event("content_block_start", {"index": 0, "content_block": {
                "type": "thinking", "thinking": "", "signature": "",
            }}),
            _event("content_block_delta", {"index": 0, "delta": {"type": "thinking_delta", "thinking": thinking}}),
            _event("content_block_delta", {"index": 0, "delta": {"type": "signature_delta", "signature": "private signature"}}),
            _event("content_block_stop", {"index": 0}),
        ])
    if text:
        parts.extend([
            _event("content_block_start", {"index": 1, "content_block": {"type": "text", "text": ""}}),
            _event("content_block_delta", {"index": 1, "delta": {"type": "text_delta", "text": text}}),
            _event("content_block_stop", {"index": 1}),
        ])
    parts.append(_event("message_delta", {
        "delta": {"stop_reason": stop, "stop_sequence": None},
        "usage": delta_usage if delta_usage is not None else {"output_tokens": 19},
    }))
    if terminal:
        parts.append(_event("message_stop", {}))
    return "".join(parts).encode()


class _Bytes(httpx.AsyncByteStream):
    def __init__(self, payload, *, hang_after=False, failure=None, close_failure=None, close_hang=False):
        self.payload = payload
        self.hang_after = hang_after
        self.failure = failure
        self.close_failure = close_failure
        self.close_hang = close_hang
        self.closed = 0
        self.read_past_terminal = False

    async def __aiter__(self):
        yield self.payload
        self.read_past_terminal = True
        if self.failure:
            raise self.failure
        if self.hang_after:
            await asyncio.Event().wait()

    async def aclose(self):
        self.closed += 1
        if self.close_hang:
            await asyncio.Event().wait()
        if self.close_failure:
            raise self.close_failure


@pytest_asyncio.fixture
async def setup_model(monkeypatch):
    requests = []
    streams = []
    options = {}

    async def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        if options.get("status"):
            return httpx.Response(options["status"], json={"error": {"type": "rate_limit_error", "message": "private body"}})
        if body.get("stream"):
            stream = _Bytes(options.get("payload", _sse()), **options.get("stream_options", {}))
            streams.append(stream)
            return httpx.Response(200, headers={"content-type": options.get("content_type", "text/event-stream"),
                                                "request-id": "request-1", "x-private-header": "private header"}, stream=stream)
        return httpx.Response(200, json={
            "id": "plain", "type": "message", "role": "assistant", "model": "provider-alias",
            "content": [{"type": "text", "text": "plain answer"}], "stop_reason": "end_turn",
            "stop_sequence": None, "usage": {"input_tokens": 2, "output_tokens": 3},
        })

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    sdk = anthropic.AsyncAnthropic(api_key="mock-key", base_url="https://provider.invalid", http_client=http, max_retries=0)
    model = Model(ModelClientConfig(client_provider="Anthropic", api_key="mock-key", api_base="https://provider.invalid"),
                  ModelRequestConfig(model_name="provider-alias"))
    monkeypatch.setattr(model._client, "_create_async_anthropic_client", lambda timeout=None: sdk)
    monkeypatch.setattr(model._client, "_use_shared_client", lambda: True)
    yield model, requests, streams, options, sdk
    await sdk.close()


@pytest.mark.asyncio
async def test_native_reference_latches_terminal_without_waiting_for_eof(setup_model):
    model, requests, streams, options, sdk = setup_model
    options["stream_options"] = {"hang_after": True}
    observed = []
    traced = []

    async def trace(**values):
        traced.append(values)

    response = await asyncio.wait_for(model.invoke(
        "original issue", max_tokens=64000, reference_stream_contract=ReferenceStreamContract(observed.append),
        tracer_record_data=trace,
    ), 1)
    assert response.content == "answer" and response.reasoning_content == "private plan"
    assert response.provider_metadata["stop_reason"] == "end_turn"
    assert not streams[0].read_past_terminal and streams[0].closed == 1
    assert not sdk.is_closed()
    assert requests[0]["stream"] is True and requests[0]["max_tokens"] == 64000
    assert "reference_stream_contract" not in json.dumps(requests)
    assert traced[-1]["llm_response"] is response
    assert response.usage_metadata.input_tokens == 21 and response.usage_metadata.output_tokens == 19
    assert observed[-1].event == "close_completed" and observed[-1].response_complete_seen
    assert dict(observed[-1].usage) == {
        "input_tokens": 11, "output_tokens": 19, "cache_read_input_tokens": 7, "cache_creation_input_tokens": 3,
    }
    assert observed[-1].text_length == 6 and observed[-1].reasoning_length == len("private plan")
    assert observed[-1].response_id == "message-1" and observed[-1].response_model == "provider-alias"
    assert observed[-1].request_id == "request-1" and "private header" not in repr(observed)
    first_usage = next(event for event in observed if event.event == "message_start")
    assert first_usage.usage["output_tokens"] == 0 and first_usage.usage["input_tokens"] == 11
    assert observed[-1].usage["output_tokens"] == 19
    assert "private plan" not in repr(observed) and "private signature" not in repr(observed)
    with pytest.raises(TypeError):
        observed[-1].usage["output_tokens"] = 0
    with pytest.raises(FrozenInstanceError):
        observed[-1].event = "changed"


@pytest.mark.asyncio
@pytest.mark.parametrize("payload,reason,retryable", [
    (b"", "empty_stream", True),
    (_sse(terminal=False), "missing_message_stop", True),
    (_sse(stop=None), "missing_stop_reason", False),
])
async def test_incomplete_stream_never_returns_partial_content(setup_model, payload, reason, retryable):
    model, _, streams, options, _ = setup_model
    options["payload"] = payload
    observed = []
    with pytest.raises(IncompleteReferenceStreamError) as caught:
        await model.invoke("issue", reference_stream_contract=ReferenceStreamContract(observed.append))
    assert caught.value.reason == reason and caught.value.retryable is retryable
    assert observed[-1].event == "close_completed" and streams[0].closed >= 1
    assert any(e.event == "stream_error" for e in observed)


@pytest.mark.asyncio
@pytest.mark.parametrize("content_type,payload", [("application/json", b'{"text":"private"}'), ("text/html", b"<html>private</html>")])
async def test_http_200_without_sse_is_explicitly_incompatible(setup_model, content_type, payload):
    model, requests, _, options, _ = setup_model
    options.update(content_type=content_type, payload=payload)
    with pytest.raises(IncompleteReferenceStreamError) as caught:
        await model.invoke("issue", reference_stream_contract=ReferenceStreamContract())
    assert caught.value.reason == "unsupported_response_content_type" and not caught.value.retryable
    assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stop,text", [("max_tokens", "partial but complete response"), ("refusal", ""), ("end_turn", "")])
async def test_protocol_complete_empty_refusal_and_output_limit_remain_distinct(setup_model, stop, text):
    model, _, _, options, _ = setup_model
    options["payload"] = _sse(stop=stop, text=text)
    response = await model.invoke("issue", reference_stream_contract=ReferenceStreamContract())
    assert response.content == text and response.provider_metadata["stop_reason"] == stop


@pytest.mark.asyncio
@pytest.mark.parametrize("delta,expected", [
    ({"output_tokens": 23}, {"input_tokens": 11, "output_tokens": 23}),
    ({"output_tokens": 23, "input_tokens": 0, "cache_read_input_tokens": None}, {"input_tokens": 0, "output_tokens": 23}),
])
async def test_raw_usage_presence_cumulative_values_and_explicit_zero(setup_model, delta, expected):
    model, _, _, options, _ = setup_model
    options["payload"] = _sse(usage={"input_tokens": 11, "output_tokens": 0}, delta_usage=delta)
    observed = []
    response = await model.invoke("issue", reference_stream_contract=ReferenceStreamContract(observed.append))
    assert dict(observed[-1].usage) == expected
    assert set(observed[-1].usage_fields) == set(expected)
    assert "cache_read_input_tokens" not in observed[-1].usage
    assert response.usage_metadata.output_tokens == 23
    assert observed[-1].usage_is_partial is False


@pytest.mark.asyncio
async def test_explicit_none_usage_does_not_erase_previously_observed_input_or_cache(setup_model):
    model, _, _, options, _ = setup_model
    options["payload"] = _sse(delta_usage={"output_tokens": 23, "input_tokens": None,
                                          "cache_read_input_tokens": None, "cache_creation_input_tokens": None})
    observed = []
    response = await model.invoke("issue", reference_stream_contract=ReferenceStreamContract(observed.append))
    assert dict(observed[-1].usage) == {
        "input_tokens": 11, "cache_read_input_tokens": 7, "cache_creation_input_tokens": 3, "output_tokens": 23,
    }
    assert response.usage_metadata.input_tokens == 21


@pytest.mark.asyncio
async def test_owned_fallback_client_is_closed_once_after_native_response(setup_model, monkeypatch):
    model, _, _, _, sdk = setup_model
    monkeypatch.setattr(model._client, "_use_shared_client", lambda: False)
    close = AsyncMock(wraps=sdk.close)
    monkeypatch.setattr(sdk, "close", close)
    assert (await model.invoke("issue", reference_stream_contract=ReferenceStreamContract())).content == "answer"
    assert sdk.is_closed() and close.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("nested", [True, False])
async def test_stream_error_reports_safe_code_and_preserves_partial_observation(setup_model, nested):
    model, _, _, options, _ = setup_model
    error = {"type": "overloaded_error", "message": "private server body"}
    payload = {"type": "error", "error": error} if nested else error
    options["payload"] = _sse(terminal=False) + f"event: error\ndata: {json.dumps(payload)}\n\n".encode()
    observed = []
    with pytest.raises(BaseError) as caught:
        await model.invoke("issue", reference_stream_contract=ReferenceStreamContract(observed.append))
    failure = next(e for e in observed if e.event == "stream_error")
    assert failure.provider_error_code == "overloaded_error" and failure.text_length == 6
    assert failure.http_status == 200 and caught.value.__cause__.status_code == 200
    assert caught.value.__cause__.body == payload
    assert failure.usage_is_partial and not failure.response_complete_seen
    assert "private server body" not in repr(observed)


@pytest.mark.asyncio
@pytest.mark.parametrize("close_error", [None, RuntimeError("secondary close error")])
async def test_half_closed_stream_preserves_transport_cause(setup_model, close_error):
    model, _, _, options, _ = setup_model
    options.update(payload=_sse(terminal=False), stream_options={"failure": httpx.RemoteProtocolError("half closed"),
                                                              "close_failure": close_error})
    with pytest.raises(BaseError) as caught:
        await model.invoke("issue", reference_stream_contract=ReferenceStreamContract())
    assert isinstance(caught.value.__cause__, httpx.RemoteProtocolError)


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", [True, False])
async def test_close_error_is_secondary_to_completed_result_or_original_failure(setup_model, terminal):
    model, _, _, options, _ = setup_model
    options.update(payload=_sse(terminal=terminal), stream_options={"close_failure": RuntimeError("private close body")})
    observed = []
    if terminal:
        assert (await model.invoke("issue", reference_stream_contract=ReferenceStreamContract(observed.append))).content == "answer"
    else:
        with pytest.raises(BaseError):
            await model.invoke("issue", reference_stream_contract=ReferenceStreamContract(observed.append))
    assert observed[-1].event == "close_error" and not observed[-1].close_completed
    assert observed[-1].close_error_type == "builtins.RuntimeError"
    assert "private close body" not in repr(observed)


@pytest.mark.asyncio
@pytest.mark.parametrize("close_error", [None, RuntimeError("secondary close failure")])
async def test_external_cancellation_closes_response_and_remains_cancellation(setup_model, close_error):
    model, _, streams, options, _ = setup_model
    options.update(payload=_sse(terminal=False), stream_options={"hang_after": True, "close_failure": close_error})
    observed = []
    task = asyncio.create_task(model.invoke("issue", reference_stream_contract=ReferenceStreamContract(observed.append)))
    while not any(e.event == "first_text" for e in observed):
        await asyncio.sleep(0)
    task.cancel("user cancellation")
    with pytest.raises(asyncio.CancelledError):
        await task
    assert streams[0].closed >= 1
    assert any(e.event == "stream_cancelled" for e in observed)


@pytest.mark.asyncio
async def test_close_deadline_is_bounded_and_complete_message_is_retained(setup_model):
    model, _, _, options, _ = setup_model
    options["stream_options"] = {"close_hang": True}
    observed = []
    response = await asyncio.wait_for(model.invoke(
        "issue", reference_stream_contract=ReferenceStreamContract(observed.append, cleanup_timeout=0.02),
    ), 1)
    assert response.content == "answer"
    assert observed[-1].event == "close_error" and observed[-1].response_complete_seen
    assert observed[-1].close_error_type == "builtins.TimeoutError"
    assert len([e for e in observed if e.event == "close_started"]) == 1


@pytest.mark.asyncio
async def test_parse_error_is_not_replaced_by_cleanup_failure(setup_model, monkeypatch):
    model, _, _, options, _ = setup_model
    options["stream_options"] = {"close_failure": RuntimeError("secondary close error")}
    original = ValueError("parse failure")

    async def parse(*args):
        raise original

    monkeypatch.setattr(model._client, "_parse_response", parse)
    observed = []
    with pytest.raises(BaseError) as caught:
        await model.invoke("issue", reference_stream_contract=ReferenceStreamContract(observed.append))
    assert caught.value.__cause__ is original
    assert next(e for e in observed if e.event == "stream_error").failure_phase == "parse"
    assert observed[-1].event == "close_error" and observed[-1].response_complete_seen


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 502])
async def test_http_failure_before_response_context_has_status_without_open_marker(setup_model, status):
    model, requests, _, options, _ = setup_model
    options["status"] = status
    observed = []
    with pytest.raises(BaseError):
        await model.invoke("issue", reference_stream_contract=ReferenceStreamContract(observed.append))
    failure = next(e for e in observed if e.event == "stream_error")
    assert failure.http_status == status and not failure.response_opened
    assert failure.failure_phase == "response_open" and len(requests) == 1
    assert not any(e.event == "close_error" for e in observed)
    assert observed[-1].event == "close_completed"


@pytest.mark.asyncio
async def test_user_cancel_during_cleanup_takes_priority_over_original_read_error(setup_model, monkeypatch):
    model, _, _, options, sdk = setup_model
    original = httpx.RemoteProtocolError("original read error")
    options.update(payload=_sse(terminal=False), stream_options={"failure": original})
    monkeypatch.setattr(model._client, "_use_shared_client", lambda: False)
    closing = asyncio.Event()
    original_close = sdk.close

    async def blocked_close():
        closing.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(sdk, "close", blocked_close)
    observed = []
    task = asyncio.create_task(model.invoke("issue", reference_stream_contract=ReferenceStreamContract(observed.append)))
    await asyncio.wait_for(closing.wait(), 1)
    task.cancel("user cancellation during cleanup")
    try:
        with pytest.raises(asyncio.CancelledError) as caught:
            await task
        assert caught.value.__cause__ is original
        assert next(e for e in observed if e.event == "stream_error").failure_phase == "stream_receive"
        assert observed[-1].event == "close_error"
        assert observed[-1].close_error_type == "asyncio.exceptions.CancelledError"
    finally:
        monkeypatch.setattr(sdk, "close", original_close)


@pytest.mark.asyncio
async def test_observer_failure_and_plain_concurrent_invoke_do_not_change_results(setup_model):
    model, requests, _, _, sdk = setup_model

    def broken(_event):
        raise RuntimeError("observer failure")

    streamed, plain = await asyncio.gather(
        model.invoke("reference", reference_stream_contract=ReferenceStreamContract(broken)),
        model.invoke("primary", max_tokens=128),
    )
    assert streamed.content == "answer" and plain.content == "plain answer"
    assert sorted(bool(r.get("stream")) for r in requests) == [False, True]
    assert not sdk.is_closed()


@pytest.mark.asyncio
async def test_native_reference_uses_invoke_callbacks_and_never_global_stream_callbacks(setup_model):
    model, _, _, _, _ = setup_model
    seen = []
    registrations = []
    for event in [LLMCallEvents.LLM_INVOKE_INPUT, LLMCallEvents.LLM_INVOKE_OUTPUT,
                  LLMCallEvents.LLM_STREAM_INPUT, LLMCallEvents.LLM_STREAM_OUTPUT, LLMCallEvents.LLM_STREAM_COMPLETED]:
        async def collect(*args, _event=event, **kwargs):
            seen.append(_event)
        Runner.callback_framework.register_sync(event, collect, namespace="reference-invoke-test")
        registrations.append((event, collect))
    try:
        await model.invoke("issue", reference_stream_contract=ReferenceStreamContract())
    finally:
        for event, callback in registrations:
            Runner.callback_framework.unregister_sync(event, callback)
    assert LLMCallEvents.LLM_INVOKE_INPUT in seen and LLMCallEvents.LLM_INVOKE_OUTPUT in seen
    assert not any(event in seen for event in [LLMCallEvents.LLM_STREAM_INPUT, LLMCallEvents.LLM_STREAM_OUTPUT,
                                               LLMCallEvents.LLM_STREAM_COMPLETED])


@pytest.mark.asyncio
async def test_none_contract_does_not_add_client_keyword_and_unsupported_is_rejected(setup_model, monkeypatch):
    model, requests, _, _, _ = setup_model
    invoke = AsyncMock(return_value=AssistantMessage(content="legacy"))
    monkeypatch.setattr(model._client, "invoke", invoke)
    assert (await model.invoke("ordinary", reference_stream_contract=None)).content == "legacy"
    assert "reference_stream_contract" not in invoke.await_args.kwargs
    monkeypatch.setattr(model._client, "supports_reference_streaming", lambda: False)
    with pytest.raises(BaseError, match="unsupported"):
        await model.invoke("ordinary", reference_stream_contract=ReferenceStreamContract())
    assert not requests and invoke.await_count == 1


@pytest.mark.asyncio
async def test_public_stream_remains_a_public_chunk_stream(setup_model):
    model, requests, _, _, _ = setup_model
    chunks = [chunk async for chunk in model.stream("ordinary streaming")]
    assert "".join(chunk.content for chunk in chunks) == "answer"
    assert requests[0]["stream"] is True


@pytest.mark.asyncio
async def test_start_end_error_logs_match_transport_and_plain_metadata_is_unchanged(setup_model, monkeypatch):
    model, requests, _, options, _ = setup_model
    events = []
    monkeypatch.setattr(llm_logger, "info", lambda message, **fields: events.append(fields))
    monkeypatch.setattr(llm_logger, "error", lambda message, **fields: events.append(fields))
    await model.invoke("reference", reference_stream_contract=ReferenceStreamContract())
    options["status"] = 429
    with pytest.raises(BaseError):
        await model.invoke("failed reference", reference_stream_contract=ReferenceStreamContract())
    for event in events:
        assert event["is_stream"] is True
        if event["metadata"].get("client_name") is None:
            assert event["metadata"]["logical_api"] == "invoke"
            assert event["metadata"]["provider_transport"] == "stream"
    assert "_reference_stream_log" not in json.dumps(requests)
    events.clear()
    options.clear()
    await model.invoke("plain", max_tokens=128)
    assert all(e["is_stream"] is False for e in events)
    assert all("logical_api" not in e.get("metadata", {}) for e in events)
    assert events[0]["metadata"] == {"client_name": "Anthropic client"}


@pytest.mark.parametrize("budget", [True, 0, -1, 5.1, float("inf"), float("nan"), 10 ** 1000])
def test_contract_rejects_invalid_cleanup_budget(budget):
    with pytest.raises(BaseError):
        ReferenceStreamContract(cleanup_timeout=budget)
