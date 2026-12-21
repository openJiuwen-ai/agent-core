# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Typed stream updates from the Responses API, for callers that ask.

The streams below are written the way providers send them: OpenAI's own
endpoint, OpenRouter, and gateways that leave ids or deltas out. They are
replayed through the public ``Model`` entry point and the real Responses
client, so the stream reading, the hand-off and the callbacks all run.
"""

from __future__ import annotations

import json
from contextlib import aclosing
from typing import Optional
from unittest.mock import MagicMock

import httpx
import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.llm import (
    Model,
    ModelClientConfig,
    ModelRequestConfig,
    ModelStreamEventKind,
    OpenAIModelClient,
)
from openjiuwen.core.foundation.llm.model_clients.openai_account_model_client import DEFAULT_OPENAI_ACCOUNT_BASE_URL
from openjiuwen.core.foundation.llm.utils.responses_items import RESPONSES_ITEMS_KEY
from openjiuwen.core.foundation.llm.utils.responses_transport import OpenAIAccountResponsesTransport
from openjiuwen.core.kv_cache.kv_cache_model_hook import KVCacheModelHook
from openjiuwen.core.runner import Runner
from openjiuwen.core.runner.callback.events import LLMCallEvents
from tests.unit_tests.core.foundation.llm.test_responses_stream_reading import _ITEM_END_CASES, _TOOL_CALL_ID_CASES
from tests.unit_tests.fixtures.fake_llm_servers import (  # noqa: F401  (fake_model_server is a pytest fixture)
    StreamFault,
    fake_model_server,
    faulty_stream,
)

_MODEL = "gpt-5.6-luna"
_API_BASE = "https://api.example.test/v1"

_CREATED = {"type": "response.created", "response": {"id": "resp_1", "model": _MODEL, "status": "in_progress"}}
_IN_PROGRESS = {"type": "response.in_progress", "response": {"id": "resp_1", "status": "in_progress"}}
_COMPLETED = {"type": "response.completed", "response": {"id": "resp_1", "status": "completed"}}
_ANSWER = {
    "type": "message",
    "id": "msg_1",
    "role": "assistant",
    "status": "completed",
    "content": [{"type": "output_text", "text": "Sunny in Paris.", "annotations": []}],
}
_CALL = {
    "type": "function_call",
    "id": "fc_1",
    "call_id": "call_1",
    "name": "get_weather",
    "arguments": '{"city": "Paris"}',
    "status": "completed",
}
# Qwen's own endpoint sends no text or argument deltas: each item arrives whole at its done event.
_WHOLE_ITEMS_AT_DONE = [
    _CREATED,
    {"type": "response.output_item.added", "output_index": 0, "item": {**_ANSWER, "content": []}},
    {"type": "response.output_item.done", "output_index": 0, "item": _ANSWER},
    {"type": "response.output_item.added", "output_index": 1, "item": {**_CALL, "arguments": ""}},
    {"type": "response.output_item.done", "output_index": 1, "item": _CALL},
    {"type": "response.completed", "response": {"id": "resp_1", "status": "completed", "output": [_ANSWER, _CALL]}},
]
# The tool call comes only in the closing event's list.
_CALL_ONLY_IN_CLOSING_LIST = [
    _CREATED,
    {"type": "response.output_item.added", "output_index": 0, "item": {**_ANSWER, "content": []}},
    {"type": "response.output_text.delta", "item_id": "msg_1", "output_index": 0, "delta": "Sunny in Paris."},
    {"type": "response.output_item.done", "output_index": 0, "item": _ANSWER},
    {"type": "response.completed", "response": {"id": "resp_1", "status": "completed", "output": [_ANSWER, _CALL]}},
]
_TOKYO_CALL = {**_CALL, "id": "fc_2", "call_id": "call_2", "arguments": '{"city": "Tokyo"}'}
_BOTH_CALLS = {"call_1": _CALL["arguments"], "call_2": _TOKYO_CALL["arguments"]}


def _event(event_type: str, item_id: str, output_index: int, **fields) -> dict:
    """An event about the item ``item_id`` at ``output_index``."""
    return {"type": event_type, "item_id": item_id, "output_index": output_index, **fields}


def _closing(*output: dict) -> dict:
    """The closing event, with the reply's output list."""
    return {"type": "response.completed", "response": {"id": "resp_1", "status": "completed", "output": list(output)}}


# OpenAI's own endpoint (written with ``_blocks``): a reasoning summary then the answer,
# with a metadata event while the answer is open, and every framing event of its parts.
_SUMMARY_THINKING = {
    "type": "reasoning",
    "id": "rs_1",
    "summary": [{"type": "summary_text", "text": "Check the forecast."}],
    "content": [],
    "encrypted_content": "sealed",
}
_METADATA = {"type": "response.metadata", "response_id": "resp_1", "metadata": {}}
_OPENAI_SUMMARY_REASONING = [
    _CREATED,
    _IN_PROGRESS,
    {"type": "response.output_item.added", "output_index": 0, "item": {**_SUMMARY_THINKING, "summary": []}},
    _event("response.reasoning_summary_part.added", "rs_1", 0, summary_index=0),
    _event("response.reasoning_summary_text.delta", "rs_1", 0, summary_index=0, delta="Check the forecast."),
    _event("response.reasoning_summary_text.done", "rs_1", 0, summary_index=0, text="Check the forecast."),
    _event("response.reasoning_summary_part.done", "rs_1", 0, summary_index=0),
    {"type": "response.output_item.done", "output_index": 0, "item": _SUMMARY_THINKING},
    {
        "type": "response.output_item.added",
        "output_index": 1,
        "item": {**_ANSWER, "status": "in_progress", "content": []},
    },
    _event("response.content_part.added", "msg_1", 1, content_index=0),
    _event("response.output_text.delta", "msg_1", 1, content_index=0, delta="Sunny in Paris."),
    _METADATA,
    _event("response.output_text.done", "msg_1", 1, content_index=0, text="Sunny in Paris."),
    _event("response.content_part.done", "msg_1", 1, content_index=0),
    {"type": "response.output_item.done", "output_index": 1, "item": _ANSWER},
    _closing(_SUMMARY_THINKING, _ANSWER),
]
# Two calls, then a metadata event once every item is done.
_OPENAI_TWO_CALLS = [
    _CREATED,
    {
        "type": "response.output_item.added",
        "output_index": 0,
        "item": {**_CALL, "status": "in_progress", "arguments": ""},
    },
    _event("response.function_call_arguments.delta", "fc_1", 0, delta=_CALL["arguments"]),
    _event("response.function_call_arguments.done", "fc_1", 0, arguments=_CALL["arguments"]),
    {"type": "response.output_item.done", "output_index": 0, "item": _CALL},
    {
        "type": "response.output_item.added",
        "output_index": 1,
        "item": {**_TOKYO_CALL, "status": "in_progress", "arguments": ""},
    },
    _event("response.function_call_arguments.delta", "fc_2", 1, delta=_TOKYO_CALL["arguments"]),
    _event("response.function_call_arguments.done", "fc_2", 1, arguments=_TOKYO_CALL["arguments"]),
    {"type": "response.output_item.done", "output_index": 1, "item": _TOKYO_CALL},
    _METADATA,
    _closing(_CALL, _TOKYO_CALL),
]

# OpenRouter (written with ``_openrouter_blocks``): data lines only, keep-alive comments,
# ``[DONE]`` after the closing event, and temporary item ids. Reasoning comes as text deltas.
_KEEP_ALIVE = None
_TMP_THINKING = {
    "type": "reasoning",
    "id": "rs_tmp_1",
    "status": "completed",
    "summary": [],
    "content": [{"type": "reasoning_text", "text": "Paris, then Tokyo."}],
}
_TMP_THINKING_ADDED = {"type": "reasoning", "id": "rs_tmp_1", "status": "in_progress", "summary": []}
_TMP_ANSWER = {**_ANSWER, "id": "msg_tmp_1"}
_TMP_CALL = {**_CALL, "id": "fc_tmp_1"}
_TMP_TOKYO_CALL = {**_TOKYO_CALL, "id": "fc_tmp_2"}
# The output token limit is reached while the model reasons.
_OPENROUTER_INCOMPLETE_IN_REASONING = [
    _CREATED,
    {"type": "response.output_item.added", "output_index": 0, "item": _TMP_THINKING_ADDED},
    _event("response.reasoning_text.delta", "rs_tmp_1", 0, content_index=0, delta="Paris, "),
    _event("response.reasoning_text.delta", "rs_tmp_1", 0, content_index=0, delta="then Tokyo."),
    {"type": "response.output_item.done", "output_index": 0, "item": _TMP_THINKING},
    {
        "type": "response.incomplete",
        "response": {
            "id": "resp_1",
            "status": "incomplete",
            "incomplete_details": {"reason": "max_output_tokens"},
            "output": [_TMP_THINKING],
        },
    },
]
_OPENROUTER_KEEP_ALIVE_TWO_CALLS = [
    _KEEP_ALIVE,
    _CREATED,
    {
        "type": "response.output_item.added",
        "output_index": 0,
        "item": {**_TMP_CALL, "status": "in_progress", "arguments": ""},
    },
    _event("response.function_call_arguments.delta", "fc_tmp_1", 0, delta=_CALL["arguments"]),
    {"type": "response.output_item.done", "output_index": 0, "item": _TMP_CALL},
    _KEEP_ALIVE,
    {
        "type": "response.output_item.added",
        "output_index": 1,
        "item": {**_TMP_TOKYO_CALL, "status": "in_progress", "arguments": ""},
    },
    _event("response.function_call_arguments.delta", "fc_tmp_2", 1, delta=_TOKYO_CALL["arguments"]),
    {"type": "response.output_item.done", "output_index": 1, "item": _TMP_TOKYO_CALL},
    _closing(_TMP_CALL, _TMP_TOKYO_CALL),
]
# Reasoning text, an answer and two calls, with every framing event of their parts.
_OPENROUTER_REASONING_TEXT_MESSAGE_TWO_CALLS = [
    _CREATED,
    _IN_PROGRESS,
    {"type": "response.output_item.added", "output_index": 0, "item": _TMP_THINKING_ADDED},
    _event("response.content_part.added", "rs_tmp_1", 0, content_index=0),
    _event("response.reasoning_text.delta", "rs_tmp_1", 0, content_index=0, delta="Paris, "),
    _event("response.reasoning_text.delta", "rs_tmp_1", 0, content_index=0, delta="then Tokyo."),
    _event("response.reasoning_text.done", "rs_tmp_1", 0, content_index=0, text="Paris, then Tokyo."),
    _event("response.content_part.done", "rs_tmp_1", 0, content_index=0),
    {"type": "response.output_item.done", "output_index": 0, "item": _TMP_THINKING},
    {
        "type": "response.output_item.added",
        "output_index": 1,
        "item": {**_TMP_ANSWER, "status": "in_progress", "content": []},
    },
    _event("response.content_part.added", "msg_tmp_1", 1, content_index=0),
    _event("response.output_text.delta", "msg_tmp_1", 1, content_index=0, delta="Sunny "),
    _event("response.output_text.delta", "msg_tmp_1", 1, content_index=0, delta="in Paris."),
    _event("response.output_text.done", "msg_tmp_1", 1, content_index=0, text="Sunny in Paris."),
    _event("response.content_part.done", "msg_tmp_1", 1, content_index=0),
    {"type": "response.output_item.done", "output_index": 1, "item": _TMP_ANSWER},
    {
        "type": "response.output_item.added",
        "output_index": 2,
        "item": {**_TMP_CALL, "status": "in_progress", "arguments": ""},
    },
    _event("response.function_call_arguments.delta", "fc_tmp_1", 2, delta=_CALL["arguments"]),
    _event("response.function_call_arguments.done", "fc_tmp_1", 2, arguments=_CALL["arguments"]),
    {"type": "response.output_item.done", "output_index": 2, "item": _TMP_CALL},
    {
        "type": "response.output_item.added",
        "output_index": 3,
        "item": {**_TMP_TOKYO_CALL, "status": "in_progress", "arguments": ""},
    },
    _event("response.function_call_arguments.delta", "fc_tmp_2", 3, delta='{"city": "Tok'),
    _event("response.function_call_arguments.delta", "fc_tmp_2", 3, delta='yo"}'),
    _event("response.function_call_arguments.done", "fc_tmp_2", 3, arguments=_TOKYO_CALL["arguments"]),
    {"type": "response.output_item.done", "output_index": 3, "item": _TMP_TOKYO_CALL},
    _closing(_TMP_THINKING, _TMP_ANSWER, _TMP_CALL, _TMP_TOKYO_CALL),
]
# Reasoning passed on sealed: no deltas, no text, only the encrypted content at its done event.
_SEALED_THINKING = {
    "type": "reasoning",
    "id": "rs_1",
    "status": "completed",
    "summary": [],
    "encrypted_content": "sealed",
}
_OPENROUTER_SEALED_REASONING_NO_DELTAS = [
    _CREATED,
    {"type": "response.output_item.added", "output_index": 0, "item": {**_SEALED_THINKING, "status": "in_progress"}},
    {"type": "response.output_item.done", "output_index": 0, "item": _SEALED_THINKING},
    {
        "type": "response.output_item.added",
        "output_index": 1,
        "item": {**_TMP_ANSWER, "status": "in_progress", "content": []},
    },
    _event("response.output_text.delta", "msg_tmp_1", 1, content_index=0, delta="Sunny in Paris."),
    {"type": "response.output_item.done", "output_index": 1, "item": _TMP_ANSWER},
    _closing(_SEALED_THINKING, _TMP_ANSWER),
]
_SEARCH = {"type": "web_search_call", "id": "ws_1", "status": "completed", "action": {"type": "search"}}
_HOSTED_WEB_SEARCH = [
    _CREATED,
    {"type": "response.output_item.added", "output_index": 0, "item": {**_SEARCH, "status": "in_progress"}},
    {"type": "response.web_search_call.in_progress", "output_index": 0, "item_id": "ws_1"},
    {"type": "response.web_search_call.searching", "output_index": 0, "item_id": "ws_1"},
    {"type": "response.web_search_call.completed", "output_index": 0, "item_id": "ws_1"},
    {"type": "response.output_item.done", "output_index": 0, "item": _SEARCH},
    {"type": "response.output_item.added", "output_index": 1, "item": {**_ANSWER, "content": []}},
    {"type": "response.content_part.added", "item_id": "msg_1", "output_index": 1, "content_index": 0},
    {"type": "response.output_text.delta", "item_id": "msg_1", "output_index": 1, "delta": "Sunny in Paris."},
    {"type": "response.output_text.annotation.added", "item_id": "msg_1", "output_index": 1, "annotation_index": 0},
    {"type": "response.output_text.done", "item_id": "msg_1", "output_index": 1, "text": "Sunny in Paris."},
    {"type": "response.content_part.done", "item_id": "msg_1", "output_index": 1, "content_index": 0},
    {"type": "response.output_item.done", "output_index": 1, "item": _ANSWER},
    _COMPLETED,
]
# A tool call left open: its arguments have only started.
_OPEN_CALL = [
    _CREATED,
    {"type": "response.output_item.added", "output_index": 0, "item": {**_CALL, "arguments": "", "status": ""}},
    {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "output_index": 0, "delta": '{"city":'},
]
_FAILED = {
    "type": "response.failed",
    "response": {"id": "resp_1", "status": "failed", "error": {"code": "server_error", "message": "The model failed."}},
}
_ERROR = {"type": "error", "code": "rate_limit_exceeded", "message": "Too many requests."}
_CANCELLED = {"type": "response.cancelled", "response": {"id": "resp_1", "status": "cancelled"}}
_FAILURE_KINDS = (ModelStreamEventKind.RESPONSE_FAILED, ModelStreamEventKind.STREAM_INTERRUPTED)


class _FakeOpenAIAccountAuthManager:
    """Stands in for the ChatGPT-login token store."""

    def resolve_access_token(self, *, force_refresh: bool = False) -> str:
        return "fake-access-token"


def _blocks(events: list[dict]) -> list[bytes]:
    """One SSE block per event, as OpenAI's own endpoint writes them."""
    return [f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode() for event in events]


def _openrouter_blocks(events: list[Optional[dict]]) -> list[bytes]:
    """One SSE block per event, as OpenRouter writes them: data lines, keep-alive comments, ``[DONE]`` last."""
    blocks = [b": \n\n" if event is _KEEP_ALIVE else f"data: {json.dumps(event)}\n\n".encode() for event in events]
    return [*blocks, b"data: [DONE]\n\n"]


def _replaying(blocks: list[bytes], fault: Optional[StreamFault] = None) -> httpx.MockTransport:
    """An HTTP transport that answers every request with ``blocks``."""

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=faulty_stream(blocks, fault))

    return httpx.MockTransport(handler)


def _replaying_model(blocks: list[bytes], fault: Optional[StreamFault] = None) -> Model:
    """A ``Model`` on the API-key Responses client that answers every request with ``blocks``."""
    model = Model(
        ModelClientConfig(
            client_provider="OpenAI",
            api_key="sk-test-key",
            api_base=_API_BASE,
            api_mode="responses",
            verify_ssl=False,
        ),
        ModelRequestConfig(model=_MODEL),
    )
    model._client._make_responses_transport = lambda **_: OpenAIAccountResponsesTransport(
        transport=_replaying(blocks, fault)
    )
    return model


def _assert_in_order(updates: list) -> None:
    """The response starts first and ends last; each item starts, gets its deltas, and is done."""
    kinds = [update.kind for update in updates]
    assert kinds[0] == ModelStreamEventKind.RESPONSE_STARTED
    assert kinds[-1] == ModelStreamEventKind.RESPONSE_DONE
    open_items, done_items = set(), set()
    for update in updates[1:-1]:
        item = (update.item_id, update.output_index)
        if update.kind == ModelStreamEventKind.ITEM_STARTED:
            assert item not in open_items | done_items, update
            open_items.add(item)
        elif update.kind == ModelStreamEventKind.ITEM_DONE:
            assert item in open_items, update
            open_items.remove(item)
            done_items.add(item)
        elif update.kind != ModelStreamEventKind.PROVIDER_EVENT:
            assert item in open_items, update
    assert not open_items, "every started item is done"


def _joined(updates: list, kind: ModelStreamEventKind) -> str:
    return "".join(update.delta for update in updates if update.kind == kind)


# The item type each kind of delta belongs to.
_DELTA_ITEM_TYPES = {
    ModelStreamEventKind.TEXT_DELTA: "message",
    ModelStreamEventKind.REASONING_DELTA: "reasoning",
    ModelStreamEventKind.ARGUMENTS_DELTA: "function_call",
}


def _assert_updates_follow_the_chunks(chunks: list) -> int:
    """Check that each update names the item its chunk's output went to; return how many items started.

    A chunk's deltas say exactly what the chunk adds, an arguments delta under the call id and
    position of the chunk's tool call. A delta belongs to an open item of its own type. An item
    is done before another one with the same type, item id and output index starts.
    """
    open_items, started = set(), 0
    for chunk in chunks:
        updates = chunk.stream_events
        assert _joined(updates, ModelStreamEventKind.TEXT_DELTA) == (chunk.content or ""), updates
        assert _joined(updates, ModelStreamEventKind.REASONING_DELTA) == (chunk.reasoning_content or ""), updates
        arguments = [
            (update.call_id, update.tool_call_index, update.delta)
            for update in updates
            if update.kind == ModelStreamEventKind.ARGUMENTS_DELTA
        ]
        assert arguments == [(call.id, call.index, call.arguments) for call in chunk.tool_calls or () if call.arguments]
        for update in updates:
            item = (update.item_type, update.item_id, update.output_index)
            if update.kind == ModelStreamEventKind.ITEM_STARTED:
                assert item not in open_items, update
                open_items.add(item)
                started += 1
            elif update.kind == ModelStreamEventKind.ITEM_DONE:
                assert item in open_items, update
                open_items.remove(item)
            elif update.kind in _DELTA_ITEM_TYPES:
                assert (update.item_type, item in open_items) == (_DELTA_ITEM_TYPES[update.kind], True), update
    assert not open_items, "every started item is done"
    return started


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "blocks, provider_event_types, reply",
    [
        pytest.param(
            _blocks(_OPENAI_SUMMARY_REASONING),
            {"response.metadata"},
            ("Sunny in Paris.", "Check the forecast.", {}),
            id="openai-summary-reasoning",
        ),
        pytest.param(_blocks(_OPENAI_TWO_CALLS), {"response.metadata"}, ("", "", _BOTH_CALLS), id="openai-two-calls"),
        pytest.param(
            _openrouter_blocks(_OPENROUTER_INCOMPLETE_IN_REASONING),
            set(),
            ("", "Paris, then Tokyo.", {}),
            id="openrouter-incomplete-in-reasoning",
        ),
        pytest.param(
            _openrouter_blocks(_OPENROUTER_KEEP_ALIVE_TWO_CALLS),
            set(),
            ("", "", _BOTH_CALLS),
            id="openrouter-keepalive-two-calls",
        ),
        pytest.param(
            _openrouter_blocks(_OPENROUTER_REASONING_TEXT_MESSAGE_TWO_CALLS),
            set(),
            ("Sunny in Paris.", "Paris, then Tokyo.", _BOTH_CALLS),
            id="openrouter-reasoning-text-message-two-calls",
        ),
        pytest.param(
            _openrouter_blocks(_OPENROUTER_SEALED_REASONING_NO_DELTAS),
            set(),
            ("Sunny in Paris.", "", {}),
            id="openrouter-sealed-reasoning-no-deltas",
        ),
        pytest.param(
            _blocks(_WHOLE_ITEMS_AT_DONE),
            set(),
            ("Sunny in Paris.", "", {"call_1": _CALL["arguments"]}),
            id="whole-items-at-done",
        ),
        pytest.param(
            _blocks(_CALL_ONLY_IN_CLOSING_LIST),
            set(),
            ("Sunny in Paris.", "", {"call_1": _CALL["arguments"]}),
            id="call-only-in-closing-list",
        ),
        pytest.param(
            _blocks(_HOSTED_WEB_SEARCH),
            {
                "response.web_search_call.in_progress",
                "response.web_search_call.searching",
                "response.web_search_call.completed",
                "response.output_text.annotation.added",
            },
            ("Sunny in Paris.", "", {}),
            id="hosted-web-search",
        ),
    ],
)
async def test_each_stream_style_gives_ordered_updates(blocks, provider_event_types, reply):
    model = _replaying_model(blocks)
    plain = [chunk.model_dump_json() async for chunk in model.stream("Hello.")]

    chunks = [chunk async for chunk in model.stream("Hello.", stream_events=True)]

    # Asking changes no chunk: it adds chunks that hold only updates.
    assert [chunk.model_dump_json() for chunk in chunks if not chunk.carries_only_stream_events()] == plain
    updates = [update for chunk in chunks for update in chunk.stream_events]
    _assert_in_order(updates)
    # The updates rebuild the reply the chunks give.
    merged = sum(chunks[1:], chunks[0])
    calls = {call.id: call.arguments for call in merged.tool_calls or ()}
    assert (merged.content, merged.reasoning_content or "", calls) == reply
    assert _joined(updates, ModelStreamEventKind.TEXT_DELTA) == merged.content
    assert _joined(updates, ModelStreamEventKind.REASONING_DELTA) == (merged.reasoning_content or "")
    arguments = {}
    for update in updates:
        if update.kind == ModelStreamEventKind.ARGUMENTS_DELTA:
            arguments[update.call_id] = arguments.get(update.call_id, "") + update.delta
    assert arguments == calls
    # Events the reader doesn't interpret come as they are; known framing (parts, .done events) gives nothing.
    assert {update.event_type for update in updates if update.event_type} == provider_event_types


def _at_0(event_type: str, **fields) -> dict:
    """An event at output index 0, where some gateways put every item."""
    return {"type": event_type, "output_index": 0, **fields}


_THINKING = {
    "type": "reasoning",
    "id": "rs_1",
    "status": "completed",
    "summary": [],
    "content": [{"type": "reasoning_text", "text": "Think."}],
}
_SECOND_CALL = {**_CALL, "id": "fc_2", "call_id": "call_2", "name": "get_time", "arguments": '{"zone": "CET"}'}
_ANSWER_WITHOUT_ID = {key: value for key, value in _ANSWER.items() if key != "id"}
_THINKING_WITHOUT_ID = {key: value for key, value in _THINKING.items() if key != "id"}
# The stream reader's own gateway cases (reused or missing item ids and output indexes,
# repeated done events), then gateways that put several open items at one output index,
# then gateways that leave ids out around an item's added event, or out of an item whose
# output comes only in the closing event's list.
_GATEWAY_CASES = [
    *(pytest.param(events, id=f"reader-{case_id}") for case_id, events, _, _ in _ITEM_END_CASES),
    *(pytest.param(events, id=f"reader-calls-{case_id}") for case_id, events, _ in _TOOL_CALL_ID_CASES),
    pytest.param(
        [
            _at_0("response.output_item.added", item={**_THINKING, "content": []}),
            _at_0("response.reasoning_text.delta", item_id="rs_1", delta="Think."),
            _at_0("response.output_item.added", item={**_ANSWER, "content": []}),
            _at_0("response.output_text.delta", item_id="msg_1", delta="Sunny in Paris."),
            _at_0("response.output_item.done", item=_ANSWER),
            _at_0("response.output_item.done", item=_THINKING),
        ],
        id="reasoning-and-message-at-index-0",
    ),
    pytest.param(
        [
            _at_0("response.output_item.added", item={**_CALL, "arguments": ""}),
            _at_0("response.output_item.added", item={**_SECOND_CALL, "arguments": ""}),
            _at_0("response.function_call_arguments.delta", item_id="fc_1", delta='{"city": '),
            _at_0("response.function_call_arguments.delta", item_id="fc_2", delta='{"zone": "CET"}'),
            _at_0("response.function_call_arguments.delta", item_id="fc_1", delta='"Paris"}'),
            _at_0("response.output_item.done", item=_SECOND_CALL),
            _at_0("response.output_item.done", item=_CALL),
        ],
        id="parallel-calls-at-index-0",
    ),
    pytest.param(
        [
            {"type": "response.reasoning_text.delta", "delta": "Think."},
            {"type": "response.output_text.delta", "delta": "Sunny in Paris."},
            {"type": "response.output_item.done", "output_index": 0, "item": _THINKING},
            {"type": "response.output_item.done", "output_index": 1, "item": _ANSWER},
        ],
        id="reasoning-and-text-deltas-without-ids",
    ),
    pytest.param(
        [
            _at_0("response.output_text.delta", delta="Sunny "),
            _at_0("response.output_item.added", item={**_ANSWER, "content": []}),
            _at_0("response.output_text.delta", delta="in Paris."),
            _at_0("response.output_item.done", item=_ANSWER),
        ],
        id="text-delta-without-id-before-its-added-event",
    ),
    pytest.param(
        [
            _at_0("response.output_text.delta", delta="Sunny in Paris."),
            _at_0("response.output_item.added", item={**_ANSWER_WITHOUT_ID, "content": []}),
            _at_0("response.output_item.done", item=_ANSWER_WITHOUT_ID),
        ],
        id="no-ids-and-a-delta-before-the-added-event",
    ),
    pytest.param(
        [
            _at_0("response.output_item.added", item={**_ANSWER_WITHOUT_ID, "content": []}),
            _at_0("response.output_item.added", item={**_ANSWER_WITHOUT_ID, "content": []}),
            _at_0("response.output_text.delta", delta="Sunny in Paris."),
            _at_0("response.output_item.done", item=_ANSWER_WITHOUT_ID),
        ],
        id="added-event-repeated-for-an-item-without-id",
    ),
    pytest.param(
        [
            _at_0("response.output_text.delta", delta="Sunny "),
            _at_0("response.output_item.added", item={**_ANSWER, "content": []}),
            _at_0("response.output_item.added", item={**_ANSWER, "content": []}),
            _at_0("response.output_text.delta", item_id="msg_1", delta="in Paris."),
            _at_0("response.output_item.done", item=_ANSWER),
        ],
        id="added-event-repeated-after-a-delta-without-id",
    ),
    pytest.param(
        [
            _at_0("response.output_item.added", item={**_THINKING_WITHOUT_ID, "content": []}),
            {**_COMPLETED, "response": {**_COMPLETED["response"], "output": [_THINKING_WITHOUT_ID]}},
        ],
        id="reasoning-without-id-whose-text-comes-only-in-the-closing-list",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("events", _GATEWAY_CASES)
async def test_updates_pair_with_items_as_the_chunks_do(events):
    # A case that ends with its own closing event brings the reply's output list.
    closing = [] if events[-1]["type"] == "response.completed" else [_COMPLETED]
    model = _replaying_model(_blocks([_CREATED, *events, *closing]))

    chunks = [chunk async for chunk in model.stream("Hello.", stream_events=True)]

    # One item per output item of the reply: a delta never opens a second item, or lands in another item.
    saved = sum(chunks[1:], chunks[0]).metadata[RESPONSES_ITEMS_KEY]["items"]
    assert _assert_updates_follow_the_chunks(chunks) == len(saved)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "events, fault, kind, status, reason",
    [
        pytest.param(
            _OPEN_CALL + [_COMPLETED], StreamFault.cut(after=3),
            ModelStreamEventKind.STREAM_INTERRUPTED, None, "connection_lost", id="cut-while-arguments-are-written",
        ),
        pytest.param(
            _OPEN_CALL + [_COMPLETED], StreamFault.no_closing_event(),
            ModelStreamEventKind.STREAM_INTERRUPTED, None, "missing_closing_event", id="no-closing-event",
        ),
        pytest.param(
            _OPEN_CALL + [_COMPLETED], StreamFault.garbled_line(after=3),
            ModelStreamEventKind.STREAM_INTERRUPTED, None, "garbled_event", id="garbled-line",
        ),
        pytest.param(
            _OPEN_CALL + [_FAILED], None,
            ModelStreamEventKind.RESPONSE_FAILED, "failed", None, id="response-failed",
        ),
        pytest.param(
            _OPEN_CALL + [_ERROR], None,
            ModelStreamEventKind.RESPONSE_FAILED, "failed", None, id="error-event",
        ),
        pytest.param(
            _OPEN_CALL + [_CANCELLED], None,
            ModelStreamEventKind.RESPONSE_FAILED, "cancelled", "cancelled", id="response-cancelled",
        ),
    ],
)
async def test_a_broken_or_failed_stream_ends_with_its_update(events, fault, kind, status, reason):
    model = _replaying_model(_blocks(events), fault)
    chunks = []

    with pytest.raises(BaseError) as raised:
        async for chunk in model.stream("Hello.", stream_events=True):
            chunks.append(chunk)

    # The update comes last, alone in its chunk, just before the error, and names the call left open.
    assert chunks[-1].carries_only_stream_events()
    (update,) = chunks[-1].stream_events
    assert (update.kind, update.status, update.reason) == (kind, status, reason)
    assert update.message == str(raised.value.__cause__)
    assert update.open_item_ids == ("fc_1",)
    earlier = [earlier.kind for chunk in chunks[:-1] for earlier in chunk.stream_events]
    assert earlier == [
        ModelStreamEventKind.RESPONSE_STARTED,
        ModelStreamEventKind.ITEM_STARTED,
        ModelStreamEventKind.ARGUMENTS_DELTA,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "events, fault",
    [
        pytest.param(_OPEN_CALL + [_FAILED], None, id="response-failed"),
        pytest.param(_OPEN_CALL + [_COMPLETED], StreamFault.cut(after=3), id="cut-while-arguments-are-written"),
    ],
)
async def test_a_reader_that_stops_at_the_failure_update_leaves_the_failure_reported(events, fault):
    errors = []

    async def capture_error(session=None, **kwargs):  # the callback framework adds the session
        errors.append(kwargs["error"])

    framework = Runner.callback_framework
    framework.register_sync(LLMCallEvents.LLM_CALL_ERROR, capture_error, namespace="test-stream-failure-update")
    try:
        async with aclosing(_replaying_model(_blocks(events), fault).stream("Hello.", stream_events=True)) as chunks:
            async for chunk in chunks:
                failures = [update for update in chunk.stream_events if update.kind in _FAILURE_KINDS]
                if failures:
                    break
    finally:
        framework.unregister_sync(LLMCallEvents.LLM_CALL_ERROR, capture_error)

    # Reported before the update reached the reader, so stopping there loses no error.
    assert [str(error) for error in errors] == [failures[0].message]


def _streamer(setup: str):
    """What the caller streams from: a ``Model``, or the deprecated hand-off of ``OpenAIModelClient`` itself."""
    responses = {"api_key": "sk-test-key", "api_base": _API_BASE, "api_mode": "responses", "verify_ssl": False}
    if setup == "openai_client_hand_off":
        return OpenAIModelClient(
            ModelRequestConfig(model=_MODEL), ModelClientConfig(client_provider="OpenAI", **responses)
        )
    configs = {
        "api_key_responses": ModelClientConfig(client_provider="OpenAI", **responses),
        "chatgpt_login": ModelClientConfig(
            client_provider="OpenAIAccount",
            api_key="",
            api_base=DEFAULT_OPENAI_ACCOUNT_BASE_URL,
            verify_ssl=False,
            openai_account_auth_manager=_FakeOpenAIAccountAuthManager(),
        ),
        "chat": ModelClientConfig(
            client_provider="OpenAI", api_key="sk-test-key", api_base=_API_BASE, verify_ssl=False
        ),
    }
    return Model(configs[setup], ModelRequestConfig(model=_MODEL))


@pytest.mark.asyncio
@pytest.mark.parametrize("setup", ["api_key_responses", "chatgpt_login", "openai_client_hand_off", "chat"])
async def test_stream_events_reach_no_request_body(fake_model_server, monkeypatch, setup):
    model_logger = MagicMock()
    monkeypatch.setattr("openjiuwen.core.foundation.llm.model.llm_logger", model_logger)
    streamer = _streamer(setup)

    chunks = [chunk for _ in range(2) async for chunk in streamer.stream("Hello.", stream_events=True)]
    # A caller may share its keyword arguments between stream() and invoke(); invoke() drops the option.
    await streamer.invoke("Hello.", stream_events=True)

    assert len(fake_model_server.requests) == 3
    assert all("stream_events" not in json.dumps(request.body) for request in fake_model_server.requests)
    # Responses clients give updates; Chat ignores the option and says so once per model.
    assert any(chunk.stream_events for chunk in chunks) == (setup != "chat")
    warnings = [call for call in model_logger.warning.call_args_list if "stream_events" in str(call)]
    assert len(warnings) == (1 if setup == "chat" else 0)


@pytest.mark.asyncio
async def test_a_failing_support_check_leaves_no_kv_cache_lease_open(monkeypatch):
    leases = []

    async def begin(model, request_kwargs, model_name):
        leases.append(object())
        return leases[-1]

    async def end(runtime_lease, *, succeeded):
        leases.remove(runtime_lease)

    monkeypatch.setattr(KVCacheModelHook, "begin", staticmethod(begin))
    monkeypatch.setattr(KVCacheModelHook, "end", staticmethod(end))
    model = _replaying_model(_blocks(_WHOLE_ITEMS_AT_DONE))
    model._client.supports_stream_events = MagicMock(side_effect=RuntimeError("support check failed"))

    with pytest.raises(RuntimeError):
        async for _ in model.stream("Hello.", stream_events=True):
            pass

    assert leases == []


class _TransportWithoutUpdates(OpenAIAccountResponsesTransport):
    """A custom transport written before typed updates existed: its ``stream_response`` takes no ``stream_events``."""

    async def stream_response(
        self, *, body, access_token, model_name=None, session_id=None, extra_headers=None, reply_origin=None
    ):
        async for chunk in super().stream_response(
            body=body,
            access_token=access_token,
            model_name=model_name,
            session_id=session_id,
            extra_headers=extra_headers,
            reply_origin=reply_origin,
        ):
            yield chunk


def _customised_model(setup: str) -> Model:
    """A ``Model`` whose Responses client was customised before typed updates existed."""
    blocks = _blocks(_WHOLE_ITEMS_AT_DONE)
    if setup == "chatgpt_login_transport":
        return Model(
            ModelClientConfig(
                client_provider="OpenAIAccount",
                api_key="",
                api_base=DEFAULT_OPENAI_ACCOUNT_BASE_URL,
                verify_ssl=False,
                openai_account_auth_manager=_FakeOpenAIAccountAuthManager(),
                openai_account_transport=_TransportWithoutUpdates(transport=_replaying(blocks)),
            ),
            ModelRequestConfig(model=_MODEL),
        )
    model = _replaying_model(blocks)
    client = model._client
    if setup == "custom_transport":
        client._make_responses_transport = lambda **_: _TransportWithoutUpdates(transport=_replaying(blocks))
        return model
    stream_response = client._stream_response

    async def stream_response_override(*, body, timeout, session_id, extra_headers):
        async for chunk in stream_response(
            body=body, timeout=timeout, session_id=session_id, extra_headers=extra_headers
        ):
            yield chunk

    client._stream_response = stream_response_override
    return model


@pytest.mark.asyncio
@pytest.mark.parametrize("setup", ["stream_response_override", "custom_transport", "chatgpt_login_transport"])
async def test_clients_customised_before_updates_existed_still_stream(setup):
    model = _customised_model(setup)

    chunks = [chunk async for chunk in model.stream("Hello.")]

    # The option is off, so these overrides never get the keyword they don't take.
    merged = sum(chunks[1:], chunks[0])
    assert (merged.content, [call.id for call in merged.tool_calls]) == ("Sunny in Paris.", ["call_1"])
