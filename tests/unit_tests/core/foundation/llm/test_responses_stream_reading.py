# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from __future__ import annotations

import copy
import json
import pickle
from contextlib import aclosing
from unittest.mock import patch

import httpx
import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.llm import AssistantMessageChunk, ModelClientConfig, ModelRequestConfig
from openjiuwen.core.foundation.llm.model_clients.responses_model_client import ResponsesModelClient
from openjiuwen.core.foundation.llm.utils.responses_transport import OpenAIAccountResponsesTransport, _SSEBlockReader
from openjiuwen.core.foundation.llm.utils.responses_utils import (
    OpenAIAccountResponsesError,
    ResponsesStreamInterruptedError,
    build_request_body,
    parse_response,
)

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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("block", "event_name"),
    [
        ('event: response.output_text.delta\ndata: {"delta": "' + "x" * 5000 + "\n\n", "'response.output_text.delta'"),
        ("data: {not json\n\n", "without an event name"),
    ],
    ids=["long_named_event", "unnamed_event"],
)
async def test_garbled_event_raises_short_interrupted_error(block, event_name):
    with pytest.raises(ResponsesStreamInterruptedError) as exc_info:
        await _stream([_text("Hi"), block, _COMPLETED])

    error = exc_info.value
    assert error.reason == ResponsesStreamInterruptedError.GARBLED_EVENT
    assert event_name in str(error)
    assert len(str(error)) <= 500
    assert error.partial.content == "Hi"


@pytest.mark.asyncio
async def test_stream_without_closing_event_raises_with_partial_output():
    events = [_text("Half an ans"), _added(_call("fc_1", "call_1", "write")), _arguments("fc_1", '{"path":')]

    with pytest.raises(ResponsesStreamInterruptedError) as exc_info:
        await _stream(events)

    error = exc_info.value
    assert error.reason == ResponsesStreamInterruptedError.MISSING_CLOSING_EVENT
    assert error.partial.content == "Half an ans"
    assert [(call.name, call.arguments) for call in error.partial.tool_calls] == [("write", '{"path":')]


@pytest.mark.asyncio
async def test_empty_stream_raises_without_partial_output():
    with pytest.raises(ResponsesStreamInterruptedError) as exc_info:
        await _transport([]).create_response(body=_body(), access_token="token")

    assert exc_info.value.reason == ResponsesStreamInterruptedError.MISSING_CLOSING_EVENT
    assert exc_info.value.partial is None


@pytest.mark.parametrize(
    "round_trip",
    [copy.copy, copy.deepcopy, lambda error: pickle.loads(pickle.dumps(error))],
    ids=["copy", "deepcopy", "pickle"],
)
def test_interrupted_error_survives_copy_and_pickle(round_trip):
    error = ResponsesStreamInterruptedError(
        "Responses stream connection was lost.",
        reason=ResponsesStreamInterruptedError.CONNECTION_LOST,
        partial=AssistantMessageChunk(content="Hel", finish_reason="null"),
    )

    restored = round_trip(error)

    assert type(restored) is ResponsesStreamInterruptedError
    assert str(restored) == "Responses stream connection was lost."
    assert restored.reason == ResponsesStreamInterruptedError.CONNECTION_LOST
    assert restored.partial.content == "Hel"


@pytest.mark.asyncio
async def test_dropped_connection_raises_connection_lost():
    with pytest.raises(ResponsesStreamInterruptedError) as exc_info:
        await _stream([_text("Hel")], drop=True)

    error = exc_info.value
    assert error.reason == ResponsesStreamInterruptedError.CONNECTION_LOST
    assert "RemoteProtocolError" in str(error)
    assert isinstance(error.__cause__, httpx.RemoteProtocolError)
    assert error.partial.content == "Hel"


@pytest.mark.asyncio
async def test_cancelled_stream_is_an_error_that_is_not_retried():
    events = [_text("Hi"), {"type": "response.cancelled", "response": {"status": "cancelled"}}]

    with pytest.raises(OpenAIAccountResponsesError) as exc_info:
        await _stream(events)

    assert not isinstance(exc_info.value, ResponsesStreamInterruptedError)
    assert exc_info.value.details == {"should_retry": False}


@pytest.mark.asyncio
async def test_events_after_closing_event_are_ignored():
    events = [_text("Done."), _COMPLETED, _text(" Extra"), "data: {garbled\n\n", {"type": "error", "message": "late"}]

    merged = await _stream(events)

    assert merged.content == "Done."
    assert merged.finish_reason == "stop"


@pytest.mark.asyncio
async def test_connection_drop_after_closing_event_is_ignored():
    merged = await _stream([_text("Done."), _COMPLETED], drop=True)

    assert merged.content == "Done."
    assert merged.finish_reason == "stop"


@pytest.mark.asyncio
async def test_data_ignored_after_closing_event_is_logged(monkeypatch):
    debug_lines = []
    monkeypatch.setattr(
        "openjiuwen.core.foundation.llm.utils.responses_transport.logger.debug",
        lambda message, *args, **kwargs: debug_lines.append(message % args),
    )

    await _stream([_text("Done."), _COMPLETED, _text(" Extra")], drop=True)

    assert any("event after the closing event (event: response.output_text.delta)" in line for line in debug_lines)
    assert any("read error after the closing event" in line for line in debug_lines)


@pytest.mark.asyncio
async def test_closing_event_without_its_blank_line_before_a_drop_finishes():
    closing_block = 'event: response.completed\ndata: {"response": {"status": "completed"}}\n'
    transport = _raw_transport(
        [_sse([_text("Done.")]).decode() + closing_block],
        error=httpx.RemoteProtocolError("peer closed connection"),
    )

    merged = await _merged(transport.stream_response(body=_body(), access_token="token"))

    assert (merged.content, merged.finish_reason) == ("Done.", "stop")


@pytest.mark.asyncio
async def test_body_ending_in_the_middle_of_an_event_misses_its_closing_event():
    transport = _raw_transport([_sse([_text("Hi")]).decode() + 'event: response.output_text.delta\ndata: {"delta": "x'])

    with pytest.raises(ResponsesStreamInterruptedError) as exc_info:
        await _merged(transport.stream_response(body=_body(), access_token="token"))

    assert exc_info.value.reason == ResponsesStreamInterruptedError.MISSING_CLOSING_EVENT
    assert exc_info.value.partial.content == "Hi"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "reason", "words"),
    [
        (httpx.ReadTimeout("timed out"), ResponsesStreamInterruptedError.CONNECTION_LOST, "lost or timed out"),
        (httpx.DecodingError("bad gzip data"), ResponsesStreamInterruptedError.GARBLED_EVENT, "could not be decoded"),
    ],
    ids=["read_timeout", "decoding_error"],
)
async def test_read_errors_become_interrupted_errors(error, reason, words):
    transport = _raw_transport([_sse([_text("Hi")]).decode()], error=error)

    with pytest.raises(ResponsesStreamInterruptedError) as exc_info:
        await _merged(transport.stream_response(body=_body(), access_token="token"))

    assert exc_info.value.reason == reason
    assert words in str(exc_info.value)
    assert exc_info.value.__cause__ is error
    assert exc_info.value.partial.content == "Hi"


@pytest.mark.asyncio
async def test_untyped_error_payload_is_a_provider_error():
    """Some OpenAI-compatible proxies send an error Chat-style, with no event name and no type."""
    error_block = 'data: {"error": {"code": "context_length_exceeded", "message": "Too many tokens."}}\n\n'

    with pytest.raises(OpenAIAccountResponsesError) as exc_info:
        await _stream([_text("Hi"), error_block])

    assert not isinstance(exc_info.value, ResponsesStreamInterruptedError)
    assert str(exc_info.value) == "Error code: context_length_exceeded - Too many tokens."


@pytest.mark.asyncio
@pytest.mark.parametrize("event_type", ["error", "response.failed"])
async def test_plain_text_error_event_is_a_provider_error_with_its_text(event_type):
    # The marker sits past character 200, which a garbled-event sample would cut off.
    text = "Request rejected. " * 15 + "insufficient_quota"

    with pytest.raises(OpenAIAccountResponsesError) as exc_info:
        await _stream([_text("Hi"), f"event: {event_type}\ndata: {text}\n\n"])

    assert not isinstance(exc_info.value, ResponsesStreamInterruptedError)
    assert f"'{event_type}' event that is not JSON" in str(exc_info.value)
    assert "insufficient_quota" in str(exc_info.value)
    assert len(str(exc_info.value)) <= 500


@pytest.mark.asyncio
async def test_body_that_is_not_an_event_stream_is_shown_in_the_error():
    transport = _raw_transport(['{"error": {"message": "model not found"}}'], content_type="application/json")

    with pytest.raises(ResponsesStreamInterruptedError) as exc_info:
        await transport.create_response(body=_body(), access_token="token")

    assert exc_info.value.reason == ResponsesStreamInterruptedError.MISSING_CLOSING_EVENT
    assert "content type: application/json" in str(exc_info.value)
    assert "model not found" in str(exc_info.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\u0085"], ids=["U+2028", "U+2029", "U+0085"])
async def test_unicode_line_separators_inside_json_are_kept(separator):
    # JSON allows them unescaped inside strings; only \r\n, \n and \r end an SSE line.
    delta_block = f'event: response.output_text.delta\ndata: {{"delta": "one{separator}two"}}\n\n'
    transport = _raw_transport([delta_block + _sse([_COMPLETED]).decode()])

    merged = await _merged(transport.stream_response(body=_body(), access_token="token"))

    assert merged.content == f"one{separator}two"


@pytest.mark.asyncio
async def test_cr_and_crlf_line_endings_are_read_across_pieces():
    pieces = [
        'event: response.output_text.delta\r\ndata: {"delta": "Hel"}\r',  # "\r\n" split between two pieces
        '\n\r\nevent: response.output_text.delta\rdata: {"delta": "lo"}\r\r',
        'event: response.completed\ndata: {"response": {"status": "completed"}}\n\n',
    ]

    merged = await _merged(_raw_transport(pieces).stream_response(body=_body(), access_token="token"))

    assert (merged.content, merged.finish_reason) == ("Hello", "stop")


@pytest.mark.asyncio
async def test_blank_line_after_a_crlf_split_across_pieces_ends_the_block():
    pieces = [
        'event: response.output_text.delta\r\ndata: {"delta": "Hel"}\r',
        "\n",  # only the "\n" of that "\r\n"
        '\nevent: response.output_text.delta\ndata: {"delta": "lo"}\n\n'  # starts with the blank line
        'event: response.completed\ndata: {"response": {"status": "completed"}}\n\n',
    ]

    merged = await _merged(_raw_transport(pieces).stream_response(body=_body(), access_token="token"))

    assert (merged.content, merged.finish_reason) == ("Hello", "stop")


# Each kind of line ending, and blank lines of another kind than the lines before them.
_MIXED_LINE_ENDINGS = (
    "event: a\r\ndata: 1\r\n\r\n"
    "event: b\rdata: 2\r\r"
    "event: c\ndata: 3\n\n"
    "event: d\r\ndata: 4\r\n\n"
    "event: e\ndata: 5\n\r"
    "event: f\rdata: 6\r\r\n"
)


def _blocks(pieces: list[str]) -> list[list[str]]:
    reader = _SSEBlockReader()
    blocks = [block for piece in pieces for block in reader.feed(piece)]
    last = reader.flush()
    return blocks + [last] if last else blocks


def test_blocks_do_not_depend_on_where_the_body_is_split():
    body = _MIXED_LINE_ENDINGS
    expected = [[f"event: {name}", f"data: {number}"] for number, name in enumerate("abcdef", start=1)]

    assert _blocks([body]) == expected
    for i in range(1, len(body)):
        assert _blocks([body[:i], body[i:]]) == expected, i
        for j in range(i + 1, len(body)):
            assert _blocks([body[:i], body[i:j], body[j:]]) == expected, (i, j)


@pytest.mark.asyncio
async def test_reader_that_stops_early_gets_no_error():
    stream = _transport([_text("Hi"), _text(" there")]).stream_response(body=_body(), access_token="token")

    async with aclosing(stream):
        first = await anext(stream)

    assert first.content == "Hi"


def _responses_client() -> ResponsesModelClient:
    return ResponsesModelClient(
        ModelRequestConfig(model=_MODEL),
        ModelClientConfig(
            client_provider="OpenAI",
            api_key="sk-test-key",
            api_base="https://api.openai.com/v1",
            api_mode="responses",
            verify_ssl=False,
        ),
    )


@pytest.mark.asyncio
async def test_model_client_reports_broken_stream_as_model_error():
    client = _responses_client()
    with patch.object(client, "_make_responses_transport", side_effect=lambda **_: _transport([_text("Hi")])):
        with pytest.raises(BaseError) as invoke_error:
            await client.invoke("Hello.")
        with pytest.raises(BaseError) as stream_error:
            await _merged(client.stream("Hello."))

    for error in (invoke_error.value, stream_error.value):
        assert isinstance(error.__cause__, ResponsesStreamInterruptedError)
        assert "ended before its closing event" in str(error)
