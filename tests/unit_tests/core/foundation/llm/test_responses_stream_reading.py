# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from __future__ import annotations

import json

import httpx
import pytest

from openjiuwen.core.foundation.llm.utils.responses_transport import OpenAIAccountResponsesTransport
from openjiuwen.core.foundation.llm.utils.responses_utils import build_request_body, parse_response

_MODEL = "gpt-5.6-luna"
_COMPLETED = {"type": "response.completed", "response": {"status": "completed"}}


def _call(item_id: str, call_id: str, name: str, arguments: str = "") -> dict:
    return {"type": "function_call", "id": item_id, "call_id": call_id, "name": name, "arguments": arguments}


def _without_call_id(item: dict) -> dict:
    return {key: value for key, value in item.items() if key != "call_id"}


def _message(*parts: dict, item_id: str = "msg_1") -> dict:
    return {"type": "message", "id": item_id, "role": "assistant", "content": list(parts)}


def _output_text(text: str) -> dict:
    return {"type": "output_text", "text": text}


def _reasoning(*, summary: tuple = (), content: tuple = (), item_id: str = "rs_1") -> dict:
    return {
        "type": "reasoning",
        "id": item_id,
        "summary": [{"type": "summary_text", "text": text} for text in summary],
        "content": [{"type": "reasoning_text", "text": text} for text in content],
    }


def _added(item: dict) -> dict:
    return {"type": "response.output_item.added", "item": item}


def _done(item: dict, output_index: int = 0) -> dict:
    return {"type": "response.output_item.done", "output_index": output_index, "item": item}


def _arguments(item_id: str, delta: str) -> dict:
    return {"type": "response.function_call_arguments.delta", "item_id": item_id, "delta": delta}


def _text(delta: str, item_id: str = "msg_1") -> dict:
    return {"type": "response.output_text.delta", "item_id": item_id, "output_index": 0, "delta": delta}


def _summary(delta: str, summary_index: int, item_id: str = "rs_1") -> dict:
    return {
        "type": "response.reasoning_summary_text.delta",
        "item_id": item_id,
        "output_index": 0,
        "summary_index": summary_index,
        "delta": delta,
    }


def _sse(events: list) -> bytes:
    """SSE body for ``events``; a string is sent as it is (for example a garbled block)."""
    blocks = []
    for event in events:
        if isinstance(event, str):
            blocks.append(event)
            continue
        data = {key: value for key, value in event.items() if key != "type"}
        blocks.append(f"event: {event['type']}\ndata: {json.dumps(data)}\n\n")
    return "".join(blocks).encode()


class _Body(httpx.AsyncByteStream):
    """A response body sent in pieces, which may end with a read error (a dropped connection, say)."""

    def __init__(self, pieces: list[bytes], error: Exception | None = None):
        self._pieces = pieces
        self._error = error

    async def __aiter__(self):
        for piece in self._pieces:
            yield piece
        if self._error is not None:
            raise self._error


def _raw_transport(
    pieces: list[str], *, error: Exception | None = None, content_type: str = "text/event-stream"
) -> OpenAIAccountResponsesTransport:
    async def handler(request: httpx.Request) -> httpx.Response:
        body = _Body([piece.encode() for piece in pieces], error)
        return httpx.Response(200, stream=body, headers={"content-type": content_type})

    return OpenAIAccountResponsesTransport(transport=httpx.MockTransport(handler))


def _transport(events: list, *, drop: bool = False) -> OpenAIAccountResponsesTransport:
    error = httpx.RemoteProtocolError("peer closed connection without sending complete message body") if drop else None
    return _raw_transport([_sse(events).decode()], error=error)


def _body() -> dict:
    return build_request_body(model=_MODEL, messages="Hello.")


async def _merged(chunks):
    merged = None
    async for chunk in chunks:
        merged = merged + chunk if merged else chunk
    return merged


async def _stream(events: list, **kwargs):
    """Merge the streamed chunks, as ReActAgent does."""
    return await _merged(_transport(events, **kwargs).stream_response(body=_body(), access_token="token"))


@pytest.mark.asyncio
async def test_parallel_tool_calls_written_at_once_stay_apart():
    events = [
        _added(_call("fc_1", "call_1", "read")),
        _added(_call("fc_2", "call_2", "write")),
        _arguments("fc_1", '{"p":'),
        _arguments("fc_2", '{"q":2}'),
        _arguments("fc_1", "1}"),
        _done(_call("fc_1", "call_1", "read", '{"p":1}')),
        _done(_call("fc_2", "call_2", "write", '{"q":2}'), output_index=1),
        _COMPLETED,
    ]
    chunks = [chunk async for chunk in _transport(events).stream_response(body=_body(), access_token="token")]

    merged = chunks[0]
    for chunk in chunks[1:]:
        merged = merged + chunk

    # Each fragment carries the position of its call. The done events add none: all arguments were streamed.
    assert [chunk.tool_calls[0].index for chunk in chunks if chunk.tool_calls] == [0, 1, 0, 1, 0]
    assert [(call.id, call.name, call.arguments) for call in merged.tool_calls] == [
        ("call_1", "read", '{"p":1}'),
        ("call_2", "write", '{"q":2}'),
    ]
    assert merged.finish_reason == "tool_calls"


# (case id, events before response.completed, expected content, expected reasoning)
_ITEM_END_CASES = [
    ("text_only_at_item_end", [_done(_message(_output_text("Hello")))], "Hello", ""),
    ("text_partly_streamed", [_text("Hel"), _done(_message(_output_text("Hello")))], "Hello", ""),
    ("text_fully_streamed", [_text("Hel"), _text("lo"), _done(_message(_output_text("Hello")))], "Hello", ""),
    ("text_in_two_parts", [_done(_message(_output_text("Hel"), _output_text("lo")))], "Hello", ""),
    ("done_without_content", [_text("Hello"), _done(_message())], "Hello", ""),
    # Streamed text is already concatenated downstream and cannot be taken back.
    ("done_text_differs", [_text("Hello"), _done(_message(_output_text("Goodbye")))], "Hello", ""),
    ("text_deltas_name_only_output_index", [
        {"type": "response.output_text.delta", "output_index": 0, "delta": "Hel"},
        _done(_message(_output_text("Hello"))),
    ], "Hello", ""),
    ("text_deltas_name_no_item", [
        {"type": "response.output_text.delta", "delta": "Hel"},
        _done(_message(_output_text("Hello"))),
    ], "Hello", ""),
    ("refusal_only_at_item_end", [
        _done(_message({"type": "refusal", "refusal": "I can't help."})),
    ], "I can't help.", ""),
    ("refusal_streamed", [
        {"type": "response.refusal.delta", "item_id": "msg_1", "output_index": 0, "delta": "No."},
        _done(_message({"type": "refusal", "refusal": "No."})),
    ], "No.", ""),
    ("summary_only_at_item_end", [_done(_reasoning(summary=("Plan.", "Check.")))], "", "Plan.\nCheck."),
    # DeepSeek and GLM send readable reasoning as content[] reasoning_text parts.
    ("reasoning_text_only_at_item_end", [_done(_reasoning(content=("Think.",)))], "", "Think."),
    ("summary_partly_streamed", [
        _summary("Pl", 0), _done(_reasoning(summary=("Plan.", "Check."))),
    ], "", "Plan.\nCheck."),
    ("summary_fully_streamed", [
        _summary("Plan.", 0), _summary("Check.", 1), _done(_reasoning(summary=("Plan.", "Check.")))
    ], "", "Plan.\nCheck."),
    # A gateway may name an item differently in its deltas and its done event, or repeat the done event.
    ("done_item_without_id", [_text("Hel"), _done(_message(_output_text("Hello"), item_id=None))], "Hello", ""),
    ("done_item_with_other_id", [
        _text("Hel", item_id="msg_A"), _done(_message(_output_text("Hello"), item_id="msg_B")),
    ], "Hello", ""),
    ("deltas_with_id_only_done_with_other_id", [
        {"type": "response.output_text.delta", "item_id": "msg_A", "delta": "Hel"},
        _done(_message(_output_text("Hello"), item_id="msg_B")),
    ], "Hello", ""),
    ("deltas_with_other_output_index", [
        {"type": "response.output_text.delta", "output_index": 3, "delta": "Hel"},
        _done(_message(_output_text("Hello"))),
    ], "Hello", ""),
    ("reasoning_done_item_with_other_id", [
        _summary("Pl", 0, item_id="rs_A"), _done(_reasoning(summary=("Plan.",), item_id="rs_B")),
    ], "", "Plan."),
    ("repeated_done", [_text("Hel"), _done(_message(_output_text("Hello"))), _done(_message(_output_text("Hello")))],
     "Hello", ""),
    ("repeated_done_without_deltas", [
        _done(_message(_output_text("Hello"))), _done(_message(_output_text("Hello"))),
    ], "Hello", ""),
    # A gateway may reuse an item id or an output index for the next item; that item is not a repeat.
    ("two_messages_share_an_item_id", [
        _text("One. ", item_id="msg"),
        _done(_message(_output_text("One. "), item_id="msg")),
        _done(_message(_output_text("Two."), item_id="msg"), output_index=1),
    ], "One. Two.", ""),
    ("two_messages_without_ids_at_output_index_0", [
        _done(_message(_output_text("One. "), item_id=None)),
        _done(_message(_output_text("Two."), item_id=None)),
    ], "One. Two.", ""),
    ("two_reasoning_items_share_an_item_id", [
        _done(_reasoning(summary=("A.",), item_id="rs")),
        _done(_reasoning(summary=("B.",), item_id="rs"), output_index=1),
    ], "", "A.\nB."),
    # Reasoning parts: an index only on a part's first delta, deltas without ids, an empty part.
    ("summary_index_only_on_first_delta", [
        _summary("Plan", 0),
        {"type": "response.reasoning_summary_text.delta", "item_id": "rs_1", "output_index": 0, "delta": "ning."},
        _done(_reasoning(summary=("Planning.",))),
    ], "", "Planning."),
    ("reasoning_deltas_without_ids_for_two_items", [
        {"type": "response.reasoning_text.delta", "delta": "A"},
        _done(_reasoning(content=("A",), item_id="rs_1")),
        {"type": "response.reasoning_text.delta", "delta": "B"},
        _done(_reasoning(content=("B",), item_id="rs_2"), output_index=1),
    ], "", "A\nB"),
    ("summary_with_an_empty_part", [_summary("A", 0), _summary("B", 2), _done(_reasoning(summary=("A", "", "B")))],
     "", "A\nB"),
    # One reasoning field: content when it has text, else summary.
    ("summary_streamed_and_same_text_as_content", [
        _summary("Think.", 0), _done(_reasoning(summary=("Think.",), content=("Think.",))),
    ], "", "Think."),
    ("summary_and_other_content_at_item_end", [_done(_reasoning(summary=("Sum.",), content=("Raw.",)))], "", "Raw."),
]
_ITEM_END_IDS = [case_id for case_id, _, _, _ in _ITEM_END_CASES]


@pytest.mark.asyncio
@pytest.mark.parametrize(("case_id", "events", "content", "reasoning"), _ITEM_END_CASES, ids=_ITEM_END_IDS)
async def test_text_and_reasoning_sent_at_item_end_are_kept_once(case_id, events, content, reasoning):
    streamed = await _stream(events + [_COMPLETED])
    invoked = await _transport(events + [_COMPLETED]).create_response(body=_body(), access_token="token")

    assert (streamed.content, streamed.reasoning_content) == (content, reasoning)
    assert (invoked.content, invoked.reasoning_content or "") == (content, reasoning)


@pytest.mark.asyncio
async def test_tool_call_arguments_sent_only_at_item_end_are_kept():
    """A backend that sends tool-call arguments only in ``output_item.done``.

    DashScope's Responses documentation lists no argument delta events.
    """
    events = [
        _added(_call("fc_1", "call_1", "search")),
        _done(_call("fc_1", "call_1", "search", '{"q":"x"}')),
        _COMPLETED,
    ]

    merged = await _stream(events)

    assert [(call.name, call.arguments) for call in merged.tool_calls] == [("search", '{"q":"x"}')]


# A gateway may reuse one item id for two calls, change a call's item id at its end, repeat a done event,
# or send the call id in only one of a call's two events.
_TOOL_CALL_ID_CASES = [
    ("two_calls_share_an_item_id", [
        _added(_call("fc", "call_1", "read")),
        _arguments("fc", '{"p":1}'),
        _done(_call("fc", "call_1", "read", '{"p":1}')),
        _added(_call("fc", "call_2", "write")),
        _arguments("fc", '{"q":2}'),
        _done(_call("fc", "call_2", "write", '{"q":2}'), output_index=1),
    ], [("call_1", "read", '{"p":1}'), ("call_2", "write", '{"q":2}')]),
    ("item_id_changes_at_the_end", [
        _added(_call("fc_tmp", "call_1", "write")),
        _arguments("fc_tmp", '{"x":1}'),
        _done(_call("fc_final", "call_1", "write", '{"x":1}')),
    ], [("call_1", "write", '{"x":1}')]),
    ("repeated_done", [
        _added(_call("fc_1", "call_1", "write")),
        _arguments("fc_1", '{"x":1}'),
        _done(_call("fc_1", "call_1", "write", '{"x":1}')),
        _done(_call("fc_1", "call_1", "write", '{"x":1}')),
    ], [("call_1", "write", '{"x":1}')]),
    ("call_id_only_when_added", [
        _added(_call("fc_1", "call_1", "write")),
        _arguments("fc_1", '{"x":1}'),
        _done(_without_call_id(_call("fc_1", "call_1", "write", '{"x":1}'))),
    ], [("call_1", "write", '{"x":1}')]),
    ("call_id_only_when_done", [
        _added(_without_call_id(_call("fc_1", "call_1", "write"))),
        _arguments("fc_1", '{"x":1}'),
        _done(_call("fc_1", "call_1", "write", '{"x":1}')),
    ], [("fc_1", "write", '{"x":1}')]),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_id", "events", "expected"), _TOOL_CALL_ID_CASES, ids=[case_id for case_id, _, _ in _TOOL_CALL_ID_CASES]
)
async def test_tool_calls_with_reused_or_changed_ids_are_kept_once(case_id, events, expected):
    merged = await _stream(events + [_COMPLETED])

    assert [(call.id, call.name, call.arguments) for call in merged.tool_calls] == expected


@pytest.mark.asyncio
async def test_streamed_reasoning_parts_are_joined_like_parse_response():
    first = _reasoning(summary=("First idea.", "Second idea."))
    second = _reasoning(summary=("Another item.",), item_id="rs_2")
    events = [
        _summary("First ", 0),
        _summary("idea.", 0),
        _summary("Second idea.", 1),
        _done(first),
        _summary("Another item.", 0, item_id="rs_2"),
        _done(second, output_index=1),
        _COMPLETED,
    ]

    merged = await _stream(events)

    assert merged.reasoning_content == "First idea.\nSecond idea.\nAnother item."
    assert merged.reasoning_content == parse_response({"output": [first, second]}).reasoning_content


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        (_reasoning(summary=("Sum.",), content=("Raw.",)), "Raw."),
        (_reasoning(summary=("Think.",), content=("Think.",)), "Think."),
        (_reasoning(summary=("A", "", "B")), "A\nB"),
    ],
    ids=["content_over_summary", "same_text_in_both", "empty_summary_part"],
)
def test_parse_response_reads_one_reasoning_field(item, expected):
    assert parse_response({"output": [item]}).reasoning_content == expected
