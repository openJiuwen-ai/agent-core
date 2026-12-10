# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Reference-only wait policy using the actual SDK and in-memory SSE responses."""

import asyncio
import json
from types import SimpleNamespace

import anthropic
import httpx
import pytest
import pytest_asyncio

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.llm import (
    Model, ModelClientConfig, ModelRequestConfig, ReferenceStreamContract, ReferenceStreamTimeoutError,
)
from openjiuwen.core.foundation.llm.model_clients.reference_stream import _ReferenceWatchdog, _meaningful_output


def _frame(kind, **values):
    return f"event: {kind}\ndata: {json.dumps(dict(type=kind, **values))}\n\n".encode()


def _start():
    return _frame("message_start", message={
        "id": "message-watchdog", "type": "message", "role": "assistant", "model": "provider-alias",
        "content": [], "stop_reason": None, "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 0},
    })


def _thinking_start():
    return _frame("content_block_start", index=0, content_block={"type": "thinking", "thinking": "", "signature": ""})


def _thinking(text="thought"):
    return _frame("content_block_delta", index=0, delta={"type": "thinking_delta", "thinking": text})


def _text_start():
    return _frame("content_block_start", index=0, content_block={"type": "text", "text": ""})


def _text(value):
    return _frame("content_block_delta", index=0, delta={"type": "text_delta", "text": value})


def _end(stop="end_turn"):
    return _frame("message_delta", delta={"stop_reason": stop, "stop_sequence": None},
                  usage={"output_tokens": 9}) + _frame("message_stop")


class _TimedBytes(httpx.AsyncByteStream):
    def __init__(self, items, *, stall=False, close_delay=0):
        self.items = items
        self.stall = stall
        self.close_delay = close_delay
        self.closed = 0

    async def __aiter__(self):
        for delay, value in self.items:
            if delay:
                await asyncio.sleep(delay)
            yield value
        if self.stall:
            await asyncio.Event().wait()

    async def aclose(self):
        self.closed += 1
        if self.close_delay:
            await asyncio.sleep(self.close_delay)


@pytest_asyncio.fixture
async def native(monkeypatch):
    options = {"items": [(0, _start() + _end())]}
    requests = []
    streams = []
    opening = asyncio.Event()

    async def handler(request):
        requests.append(json.loads(request.content))
        opening.set()
        if options.get("header_delay"):
            await asyncio.sleep(options["header_delay"])
        stream = _TimedBytes(options["items"], stall=options.get("stall", False),
                             close_delay=options.get("close_delay", 0))
        streams.append(stream)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    sdk = anthropic.AsyncAnthropic(api_key="mock-key", base_url="https://provider.invalid", http_client=http, max_retries=0)
    model = Model(ModelClientConfig(client_provider="Anthropic", api_key="mock-key", api_base="https://provider.invalid"),
                  ModelRequestConfig(model_name="provider-alias"))
    monkeypatch.setattr(model._client, "_create_async_anthropic_client", lambda timeout=None: sdk)
    monkeypatch.setattr(model._client, "_use_shared_client", lambda: True)
    yield model, options, requests, streams, opening, sdk
    await sdk.close()


@pytest.mark.asyncio
async def test_first_output_wait_covers_response_opening_and_preserves_entered_guard(native, monkeypatch):
    model, options, requests, _, _, sdk = native
    options["header_delay"] = 0.2
    monkeypatch.setattr(ReferenceStreamTimeoutError, "status_code", 181001, raising=False)
    events = []
    with pytest.raises(ReferenceStreamTimeoutError) as caught:
        await model.invoke("issue", reference_stream_contract=ReferenceStreamContract(
            events.append, first_output_timeout=0.05, idle_timeout=0.05,
        ))
    error = caught.value
    assert error.kind == "first_output" and error.source == "reference_watchdog"
    assert error.budget_seconds == 0.05 and error.waited_seconds >= 0.05
    assert error.retryable and not error.response_complete_seen
    failure = next(e for e in events if e.event == "stream_error")
    assert not failure.response_opened and failure.failure_phase == "response_open"
    assert failure.http_status is None
    assert failure.timeout_kind == "first_output" and failure.timeout_source == error.source
    assert failure.timeout_budget_seconds == error.budget_seconds
    assert failure.timeout_waited_seconds == error.waited_seconds
    assert not any(e.event == "close_error" for e in events)
    assert not sdk.is_closed() and len(requests) == 1
    assert "first_output_timeout" not in json.dumps(requests) and "idle_timeout" not in json.dumps(requests)


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_status", [True, 0, 99, 600, 181001])
async def test_watchdog_does_not_overwrite_observed_http_status_with_framework_status(native, monkeypatch, invalid_status):
    model, options, _, _, _, _ = native
    options["items"] = [(0, _start() + _thinking_start() + _thinking())]
    options["stall"] = True
    monkeypatch.setattr(ReferenceStreamTimeoutError, "status_code", invalid_status, raising=False)
    events = []
    with pytest.raises(ReferenceStreamTimeoutError) as caught:
        await model.invoke("issue", reference_stream_contract=ReferenceStreamContract(
            events.append, first_output_timeout=0.3, idle_timeout=0.05,
        ))
    assert caught.value.kind == "idle"
    failure = next(e for e in events if e.event == "stream_error")
    assert failure.response_opened and failure.http_status == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("framing", ["role_only", "ping", "usage", "signature", "empty_text", "empty_tool"])
async def test_framing_does_not_satisfy_first_output_budget(native, framing):
    model, options, _, _, _, _ = native
    frame = {
        "role_only": _start(),
        "ping": _frame("ping"),
        "usage": _frame("message_delta", delta={"stop_reason": None}, usage={"output_tokens": 0}),
        "signature": _frame("content_block_delta", index=0, delta={"type": "signature_delta", "signature": "opaque"}),
        "empty_text": _frame("content_block_delta", index=0, delta={"type": "text_delta", "text": ""}),
        "empty_tool": _frame("content_block_start", index=1,
                             content_block={"type": "tool_use", "id": "tool-1", "name": "", "input": {}}),
    }[framing]
    initial = _text_start() if framing == "empty_text" else _thinking_start()
    options["items"] = [(0, _start() + initial)] + [(0.02, frame)] * 8
    options["stall"] = True
    events = []
    with pytest.raises(ReferenceStreamTimeoutError) as caught:
        await model.invoke("issue", reference_stream_contract=ReferenceStreamContract(
            events.append, first_output_timeout=0.07, idle_timeout=0.2,
        ))
    assert caught.value.kind == "first_output"
    assert not any(e.event == "first_meaningful" for e in events)
    assert next(e for e in events if e.event == "stream_error").timeout_kind == "first_output"


@pytest.mark.asyncio
@pytest.mark.parametrize("framing", ["ping", "usage", "signature", "empty_text", "empty_tool"])
async def test_framing_does_not_renew_idle_budget(native, framing):
    model, options, _, _, _, _ = native
    frame = {
        "ping": _frame("ping"),
        "usage": _frame("message_delta", delta={"stop_reason": None}, usage={"output_tokens": 1}),
        "signature": _frame("content_block_delta", index=0, delta={"type": "signature_delta", "signature": "opaque"}),
        "empty_text": _frame("content_block_delta", index=0, delta={"type": "text_delta", "text": ""}),
        "empty_tool": _frame("content_block_start", index=1,
                             content_block={"type": "tool_use", "id": "tool-1", "name": "", "input": {}}),
    }[framing]
    initial = _text_start() + _text("visible") if framing == "empty_text" else _thinking_start() + _thinking()
    options["items"] = [(0, _start() + initial)] + [(0.02, frame)] * 8
    options["stall"] = True
    with pytest.raises(ReferenceStreamTimeoutError) as caught:
        await model.invoke("issue", reference_stream_contract=ReferenceStreamContract(
            first_output_timeout=0.2, idle_timeout=0.07,
        ))
    assert caught.value.kind == "idle" and caught.value.waited_seconds >= 0.07


@pytest.mark.asyncio
@pytest.mark.parametrize("observer", [None, "raises"])
@pytest.mark.parametrize("kind", ["thinking", "text"])
async def test_continuous_output_renews_idle_independently_of_observer(native, observer, kind):
    model, options, _, _, _, _ = native
    start = _thinking_start() if kind == "thinking" else _text_start()
    delta = _thinking() if kind == "thinking" else _text("visible")
    options["items"] = [(0, _start() + start)] + [(0.02, delta)] * 12 + [
        (0, _frame("content_block_stop", index=0) + _end()),
    ]

    def broken(_event):
        raise RuntimeError("diagnostic failure")

    response = await model.invoke("issue", reference_stream_contract=ReferenceStreamContract(
        broken if observer else None, first_output_timeout=0.1, idle_timeout=0.07,
    ))
    if kind == "thinking":
        assert response.content == "" and response.reasoning_content == "thought" * 12
    else:
        assert response.content == "visible" * 12
    assert response.provider_metadata["stop_reason"] == "end_turn"


@pytest.mark.asyncio
async def test_nonempty_tool_name_satisfies_first_output_and_arguments_renew_idle(native):
    model, options, _, _, _, _ = native
    # Scale the delays and budgets together so the idle-renewal semantics stay
    # the same while leaving enough margin for a loaded parallel test runner.
    options["items"] = [(0, _start()), (0.2, _frame("content_block_start", index=0,
        content_block={"type": "tool_use", "id": "tool-1", "name": "lookup", "input": {}})),
        (0.4, _frame("content_block_delta", index=0, delta={"type": "input_json_delta", "partial_json": '{"a":'})),
        (0.4, _frame("content_block_delta", index=0, delta={"type": "input_json_delta", "partial_json": '1}'})),
        (0, _frame("content_block_stop", index=0) + _end("tool_use"))]
    response = await model.invoke("issue", reference_stream_contract=ReferenceStreamContract(
        first_output_timeout=0.5, idle_timeout=0.7,
    ))
    assert response.tool_calls[0].name == "lookup" and response.tool_calls[0].arguments == '{"a": 1}'


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["end_turn", "refusal", "max_tokens"])
async def test_complete_empty_response_returns_without_waiting_for_meaningful_output(native, stop):
    model, options, _, _, _, _ = native
    options["items"] = [(0, _start() + _end(stop))]
    events = []
    response = await model.invoke("issue", reference_stream_contract=ReferenceStreamContract(
        events.append, first_output_timeout=0.3, idle_timeout=0.01,
    ))
    assert response.content == "" and response.provider_metadata["stop_reason"] == stop
    assert any(e.event == "message_stop" for e in events)
    assert not any(e.event == "first_meaningful" or e.timeout_kind is not None for e in events)


@pytest.mark.asyncio
async def test_watchdog_stops_at_message_stop_before_parser_and_cleanup(native, monkeypatch):
    model, options, _, _, _, _ = native
    options["items"] = [(0, _start() + _thinking_start() + _thinking() + _frame("content_block_stop", index=0) + _end())]
    options["close_delay"] = 0.06
    original = model._client._parse_response

    async def slow_parse(*args):
        await asyncio.sleep(0.06)
        return await original(*args)

    monkeypatch.setattr(model._client, "_parse_response", slow_parse)
    response = await model.invoke("issue", reference_stream_contract=ReferenceStreamContract(
        first_output_timeout=0.3, idle_timeout=0.02, cleanup_timeout=0.3,
    ))
    assert response.provider_metadata["stop_reason"] == "end_turn"


@pytest.mark.asyncio
async def test_await_budget_excludes_consumer_processing_time():
    watchdog = _ReferenceWatchdog(ReferenceStreamContract(first_output_timeout=0.06, idle_timeout=0.06))
    await watchdog.wait(lambda: asyncio.sleep(0.01))
    await asyncio.sleep(0.08)
    await watchdog.wait(lambda: asyncio.sleep(0.01))
    assert watchdog.waited_seconds < 0.06
    watchdog.progress()
    assert watchdog.progress_seen and watchdog.waited_seconds == 0


@pytest.mark.asyncio
async def test_provider_timeout_is_not_relabelled_as_owned_watchdog():
    original = TimeoutError("provider timeout")

    async def provider():
        raise original

    watchdog = _ReferenceWatchdog(ReferenceStreamContract(first_output_timeout=0.3))
    with pytest.raises(TimeoutError) as caught:
        await watchdog.wait(provider)
    assert caught.value is original


@pytest.mark.asyncio
async def test_external_cancellation_during_opening_has_priority_over_soft_timer(native):
    model, options, _, _, opening, sdk = native
    options["header_delay"] = 0.5
    events = []
    task = asyncio.create_task(model.invoke("issue", reference_stream_contract=ReferenceStreamContract(
        events.append, first_output_timeout=1, idle_timeout=0.1,
    )))
    await opening.wait()
    task.cancel("external cancellation")
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not any(e.timeout_kind is not None for e in events)
    assert not sdk.is_closed()


@pytest.mark.asyncio
async def test_user_cancel_after_soft_timeout_takes_priority_during_cleanup(native, monkeypatch):
    model, options, _, _, _, sdk = native
    options["items"] = [(0, _start())]
    options["stall"] = True
    monkeypatch.setattr(model._client, "_use_shared_client", lambda: False)
    closing = asyncio.Event()
    original_close = sdk.close

    async def blocked_close():
        closing.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(sdk, "close", blocked_close)
    events = []
    task = asyncio.create_task(model.invoke("issue", reference_stream_contract=ReferenceStreamContract(
        events.append, first_output_timeout=0.05, idle_timeout=0.05,
    )))
    await asyncio.wait_for(closing.wait(), 1)
    task.cancel("user cancellation after soft deadline")
    try:
        with pytest.raises(asyncio.CancelledError) as caught:
            await task
        assert isinstance(caught.value.__cause__, ReferenceStreamTimeoutError)
        assert caught.value.__cause__.kind == "first_output"
        assert any(e.event == "stream_error" and e.timeout_kind == "first_output" for e in events)
        assert events[-1].event == "close_error"
    finally:
        monkeypatch.setattr(sdk, "close", original_close)


@pytest.mark.asyncio
async def test_logical_owner_can_cancel_during_continuous_meaningful_output(native):
    model, options, _, _, _, _ = native
    options["items"] = [(0, _start() + _thinking_start())] + [(0.02, _thinking())] * 30
    options["stall"] = True
    events = []
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.14):
            await model.invoke("issue", reference_stream_contract=ReferenceStreamContract(
                events.append, first_output_timeout=1, idle_timeout=1,
            ))
    assert not any(e.timeout_kind is not None for e in events)
    assert any(e.event == "stream_cancelled" for e in events)


@pytest.mark.asyncio
async def test_none_watchdogs_preserve_old_contract_and_positionals(native):
    model, options, _, _, _, _ = native
    options["header_delay"] = 0.08
    options["items"] = [(0.08, _start() + _end())]
    contract = ReferenceStreamContract(None, 0.2)
    assert contract.first_output_timeout is None and contract.idle_timeout is None
    assert (await model.invoke("issue", reference_stream_contract=contract)).content == ""
    with pytest.raises(TypeError):
        ReferenceStreamContract(None, 0.2, 0.1)


@pytest.mark.asyncio
async def test_ordinary_invoke_parser_timeout_keeps_old_wrapping(native, monkeypatch):
    model, _, _, _, _, _ = native
    original = ReferenceStreamTimeoutError("idle", budget_seconds=1, waited_seconds=1)

    async def fail(*args):
        raise original

    # Use a valid ordinary JSON response; the opt-in guard must remain false.
    async def plain(**kwargs):
        return SimpleNamespace(content=[], usage=None, stop_reason="end_turn")

    sdk = native[-1]
    monkeypatch.setattr(sdk.messages, "create", plain)
    monkeypatch.setattr(model._client, "_parse_response", fail)
    with pytest.raises(BaseError) as caught:
        await model.invoke("ordinary", reference_stream_contract=None)
    assert not isinstance(caught.value, ReferenceStreamTimeoutError) and caught.value.__cause__ is original


@pytest.mark.parametrize("field", ["first_output_timeout", "idle_timeout"])
@pytest.mark.parametrize("value", [0, -1, True, float("inf"), float("nan"), "1", 10 ** 1000])
def test_watchdog_contract_rejects_invalid_values(field, value):
    with pytest.raises(BaseError):
        ReferenceStreamContract(**{field: value})


@pytest.mark.parametrize("kind", ["role_only", "signature_delta", "message_start", "message_delta", "ping"])
def test_framing_predicate_does_not_use_observed_counts(kind):
    event = SimpleNamespace(type=kind, content_block=SimpleNamespace(type="tool_use", name="", input={}))
    assert not _meaningful_output(event)
