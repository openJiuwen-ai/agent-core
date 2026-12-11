# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Each Responses reply saves the items the model returned, in ``metadata["responses_items"]``."""

from __future__ import annotations

import copy
import hashlib
import json

import httpx
import pytest

from openjiuwen.core.foundation.llm import Model, ModelClientConfig, ModelRequestConfig
from openjiuwen.core.foundation.llm.model_clients.base_model_client import BaseModelClient
from openjiuwen.core.foundation.llm.model_clients.openai_account_model_client import DEFAULT_OPENAI_ACCOUNT_BASE_URL
from openjiuwen.core.foundation.llm.utils.responses_items import reply_items_summary
from openjiuwen.core.foundation.llm.utils.responses_transport import OpenAIAccountResponsesTransport
from openjiuwen.core.foundation.llm.utils.responses_utils import (
    ResponsesStreamInterruptedError,
    build_request_body,
)
from tests.unit_tests.fixtures.fake_llm_servers import fake_model_server  # noqa: F401  (a fixture)

_MODEL = "gpt-5.6-luna"
_ORIGIN = {"provider": "openai", "host": "api.openai.com", "model": _MODEL}
_REASONING = {
    "type": "reasoning",
    "id": "rs_1",
    "summary": [{"type": "summary_text", "text": "Plan."}],
    "encrypted_content": "gAAAA-sealed",
}
_MESSAGE = {
    "type": "message",
    "id": "msg_1",
    "role": "assistant",
    "status": "completed",
    "phase": "final_answer",
    "content": [{"type": "output_text", "text": "Hi", "annotations": []}],
}
_SEARCH = {"type": "web_search_call", "id": "ws_1", "status": "completed", "action": {"type": "search", "query": "x"}}


def _call(number: int, name: str, arguments: str) -> dict:
    return {
        "type": "function_call",
        "id": f"fc_{number}",
        "call_id": f"call_{number}",
        "name": name,
        "arguments": arguments,
        "status": "completed",
    }


def _done(item: dict, output_index: int) -> dict:
    return {"type": "response.output_item.done", "output_index": output_index, "item": item}


def _text(delta: str, output_index: int | None, item_id: str | None = None) -> dict:
    return {"type": "response.output_text.delta", "item_id": item_id, "output_index": output_index, "delta": delta}


def _message(text: str, item_id: str | None, **fields) -> dict:
    return {**_MESSAGE, "id": item_id, "content": [{"type": "output_text", "text": text}] if text else [], **fields}


def _completed(output: list, **response) -> dict:
    return {"type": "response.completed", "response": {"status": "completed", "output": output, **response}}


def _saved(*items: dict, reasoning_tokens: int = 0) -> dict:
    return {
        "responses_items": {
            "version": 1,
            "origin": _ORIGIN,
            "reasoning_tokens": reasoning_tokens,
            "items": list(items),
        },
    }


def _sse(events: list) -> bytes:
    blocks = []
    for event in events:
        data = {key: value for key, value in event.items() if key != "type"}
        blocks.append(f"event: {event['type']}\ndata: {json.dumps(data)}\n\n")
    return "".join(blocks).encode()


def _transport(events: list) -> OpenAIAccountResponsesTransport:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_sse(events), headers={"content-type": "text/event-stream"})

    return OpenAIAccountResponsesTransport(transport=httpx.MockTransport(handler))


async def _chunks(events: list, **kwargs) -> list:
    stream = _transport(events).stream_response(
        body=build_request_body(model=_MODEL, messages="Hello."), access_token="token", **kwargs
    )
    return [chunk async for chunk in stream]


def _merged(chunks: list):
    merged = None
    for chunk in chunks:
        merged = merged + chunk if merged else chunk
    return merged


@pytest.mark.asyncio
async def test_closing_chunk_saves_every_item_of_the_reply():
    fc_1, fc_2 = _call(1, "search", '{"q": "a"}'), _call(2, "open", '{"id": 1}')
    # The done event's copy of the reasoning item lacks the sealed content; the closing event's copy is saved.
    unsealed = {key: value for key, value in _REASONING.items() if key != "encrypted_content"}
    events = [
        {"type": "response.reasoning_summary_text.delta", "item_id": "rs_1", "output_index": 0,
         "summary_index": 0, "delta": "Plan."},
        _done(unsealed, 0),
        {"type": "response.output_text.delta", "item_id": "msg_1", "output_index": 1, "delta": "Hi"},
        _done(_MESSAGE, 1),
        {"type": "response.output_item.added", "output_index": 2, "item": {**fc_1, "arguments": ""}},
        {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "output_index": 2,
         "delta": '{"q": "a"}'},
        _done(fc_1, 2),
        _done(fc_2, 3),
        _done(_SEARCH, 4),
        _completed(
            [_REASONING, _MESSAGE, fc_1, fc_2, _SEARCH],
            usage={"input_tokens": 9, "output_tokens": 900, "output_tokens_details": {"reasoning_tokens": 812}},
        ),
    ]

    chunks = await _chunks(events, reply_origin=_ORIGIN)

    assert [chunk.metadata for chunk in chunks[:-1]] == [{}] * (len(chunks) - 1)
    assert chunks[-1].metadata == _saved(
        _REASONING,
        {"type": "message", "role": "assistant", "status": "completed", "phase": "final_answer"},
        {"type": "function_call", "call_id": "call_1", "name": "search", "status": "completed"},
        {"type": "function_call", "call_id": "call_2", "name": "open", "status": "completed"},
        _SEARCH,
        reasoning_tokens=812,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("closing", [
    pytest.param(_completed([]), id="completed_with_an_empty_output"),
    pytest.param({"type": "response.incomplete", "response": {"status": "incomplete"}}, id="incomplete"),
])
async def test_done_items_are_saved_in_output_order_when_the_closing_event_lists_none(closing):
    fc_1 = _call(1, "search", "{}")

    chunks = await _chunks([_done(fc_1, 1), _done(_MESSAGE, 0), closing], reply_origin=_ORIGIN)

    assert chunks[-1].metadata == _saved(
        {"type": "message", "role": "assistant", "status": "completed", "phase": "final_answer"},
        {"type": "function_call", "call_id": "call_1", "name": "search", "status": "completed"},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("delta_item_id", [pytest.param("msg_1", id="delta_names_the_item"),
                                           pytest.param(None, id="delta_without_an_item_id")])
@pytest.mark.parametrize("closing_lists", [pytest.param(False, id="closing_output_empty"),
                                           pytest.param(True, id="closing_lists_it_without_text")])
@pytest.mark.parametrize("with_call", [pytest.param(True, id="text_then_call"),
                                       pytest.param(False, id="final_answer")])
async def test_a_message_whose_text_came_only_as_deltas_is_saved(with_call, closing_lists, delta_item_id):
    """The done event and the closing list may leave the text out; the reasoning must still go before it."""
    call = _call(1, "search", "{}")
    no_text = _message("", "msg_1")
    events = [_done(_REASONING, 0), _text("Let me check.", 1, delta_item_id), _done(no_text, 1),
              *([_done(call, 2)] if with_call else [])]
    output = [_REASONING, no_text, *([call] if with_call else [])] if closing_lists else []

    chunks = await _chunks(events + [_completed(output)], reply_origin=_ORIGIN)

    assert _merged(chunks).content == "Let me check."
    saved = chunks[-1].metadata["responses_items"]["items"]
    assert [item["type"] for item in saved] == ["reasoning", "message", *(["function_call"] if with_call else [])]



@pytest.mark.asyncio
@pytest.mark.parametrize("closing_lists", [pytest.param(False, id="closing_output_empty"),
                                           pytest.param(True, id="closing_lists_them_without_text")])
@pytest.mark.parametrize("message_ids", [pytest.param(("msg_1", "msg_2"), id="messages_with_ids"),
                                         pytest.param((None, None), id="messages_without_ids")])
async def test_deltas_without_item_ids_keep_only_their_own_message(message_ids, closing_lists):
    """Found by output index, the deltas' text keeps its message; a message that never got text is still left out."""
    texted, empty = _message("", message_ids[0]), _message("", message_ids[1])
    second = {**_REASONING, "id": "rs_2"}
    call = _call(1, "search", "{}")
    events = [_done(_REASONING, 0), _text("Let me check.", 1), _done(texted, 1), _done(second, 2), _done(empty, 3),
              _done(call, 4)]
    output = [_REASONING, texted, second, empty, call] if closing_lists else []

    chunks = await _chunks(events + [_completed(output)], reply_origin=_ORIGIN)

    saved = chunks[-1].metadata["responses_items"]["items"]
    assert [item["type"] for item in saved] == ["reasoning", "message", "reasoning", "function_call"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("item_id", "output_index"), [
    pytest.param("msg_1", None, id="by_item_id"),
    pytest.param(None, 1, id="by_output_index"),
    pytest.param("msg_x", 1, id="by_output_index_under_another_item_id"),
    # With neither, the delta could be any message's, so every message is kept.
    pytest.param(None, None, id="by_neither"),
])
async def test_each_way_a_delta_names_its_message_keeps_that_message(item_id, output_index):
    """No done event for the message, and the closing list has it without text: only the delta says it had some."""
    call = _call(1, "search", "{}")
    events = [_done(_REASONING, 0), _text("Let me check.", output_index, item_id), _done(call, 2)]

    chunks = await _chunks(events + [_completed([_REASONING, _message("", "msg_1"), call])], reply_origin=_ORIGIN)

    assert _merged(chunks).content == "Let me check."
    saved = chunks[-1].metadata["responses_items"]["items"]
    assert [item["type"] for item in saved] == ["reasoning", "message", "function_call"]


_TEXT_DELTAS = [
    {"type": "response.output_text.delta", "item_id": "msg_1", "output_index": 0, "delta": "H"},
    {"type": "response.output_text.delta", "item_id": "msg_1", "output_index": 0, "delta": "i"},
]
_SEALED_ONLY = {"type": "reasoning", "summary": [], "encrypted_content": "gAAAA-other"}
_CALL_TWICE = [_call(2, "open", '{"y": 1}'), {**_call(2, "open", '{"y": 1}'), "id": "fc_8"}]
_PAIRING_CASES = [
    # Every streamed item's id is in the list: the listed items with other ids are read whole, after the streamed
    # text, even one that starts like it. A call listed again under another item id, with the call id the stream
    # delivered, is the streamed call.
    pytest.param(_TEXT_DELTAS + [_done(_call(1, "search", "{}"), 1)],
                 [_REASONING, _message("Hi again.", "msg_0"), _MESSAGE, _call(1, "search", "{}"),
                  {**_call(1, "search", "{}"), "id": "fc_9"}, _call(2, "open", "{}")],
                 "HiHi again.", "Plan.", [("call_1", "search", "{}"), ("call_2", "open", "{}")],
                 id="ids_pair_the_stream_with_the_list"),
    # A gateway may number the items differently from its done events.
    pytest.param(_TEXT_DELTAS + [_done(_MESSAGE, 0)], [_call(1, "search", "{}"), _MESSAGE], "Hi", None,
                 [("call_1", "search", "{}")], id="tool_call_listed_where_a_done_item_was"),
    # Calls with the same name and arguments are separate calls, numbered after the one already delivered.
    pytest.param([_done(_call(1, "search", "{}"), 0)], [_call(n, "search", "{}") for n in (1, 2, 3)], "", None,
                 [(f"call_{n}", "search", "{}") for n in (1, 2, 3)], id="same_call_twice_more_in_the_closing_event"),
    # A streamed item without an id, or with an id the list doesn't hold: the reply keeps exactly what was streamed.
    # The items only the list holds are saved, not read.
    pytest.param([_done(_message("One. ", None), 0), _done(_message("Two.", None), 0)],
                 [_REASONING, _message("One. ", None), _message("Two.", None)], "One. Two.", None, [],
                 id="ids_missing"),
    pytest.param([_done(_call(1, "search", "{}"), 1)], [_call(9, "search", "{}"), _message("Hi", "msg_2")], "", None,
                 [("call_1", "search", "{}")], id="ids_renamed"),
    # Nothing streamed: the reply is read from the list. A done event without text delivers nothing.
    pytest.param([_done(_message("", "msg_1"), 0)], [_REASONING, _message("Hi", "msg_2"), _call(1, "search", "{}")],
                 "Hi", "Plan.", [("call_1", "search", "{}")], id="nothing_streamed"),
    # A call only the list holds, listed twice under two item ids, is read once: after a streamed message, and when
    # nothing was streamed.
    pytest.param(_TEXT_DELTAS, [_MESSAGE, *_CALL_TWICE], "Hi", None, [("call_2", "open", '{"y": 1}')],
                 id="call_listed_twice_only_in_the_list_after_a_message"),
    pytest.param([], _CALL_TWICE, "", None, [("call_2", "open", '{"y": 1}')],
                 id="call_listed_twice_only_in_the_list_with_nothing_streamed"),
    # Done events that leave text out, with ids missing or renamed: nothing is read twice.
    pytest.param([_text("Hello", 0, "msg_1"), _done(_message("", "msg_1"), 0)], [_message("Hello", "msg_2")],
                 "Hello", None, [], id="done_event_without_text_listed_under_another_id"),
    pytest.param([{"type": "response.reasoning_summary_text.delta", "output_index": 0, "summary_index": 0,
                   "delta": "Plan."},
                  _done({**_REASONING, "id": None, "summary": []}, 0), _done(_SEALED_ONLY, 1)],
                 [{**_REASONING, "id": None}, _SEALED_ONLY], "", "Plan.", [],
                 id="reasoning_and_sealed_reasoning_without_ids"),
    pytest.param([_text("Hi", 0), _done(_message("", None), 0), _text("Hi there", 1), _done(_message("", None), 1)],
                 [_message("Hi there", None), _message("Hi", None)], "HiHi there", None, [],
                 id="text_that_starts_another_listed_in_reverse_without_ids"),
    # Without ids, an answer that only the list holds stays out of the message.
    pytest.param([_text("Checking.", 0), _done(_message("", None, phase="commentary"), 0)],
                 [_message("Checking. Done.", None), _message("Checking.", None, phase="commentary")],
                 "Checking.", None, [], id="answer_only_in_the_list_after_a_commentary_without_ids"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("events", "output", "content", "reasoning", "calls"), _PAIRING_CASES)
async def test_closing_event_items_are_paired_with_the_stream_by_id(events, output, content, reasoning, calls):
    chunks = await _chunks(events + [_completed(output)])
    merged = _merged(chunks)

    assert (merged.content, merged.reasoning_content or None) == (content, reasoning)
    assert [(call.id, call.name, call.arguments) for call in merged.tool_calls or []] == calls
    assert merged.finish_reason == ("tool_calls" if calls else "stop")
    # A recovered call carries its position among the reply's calls, as streamed fragments do.
    positions = {call_id: position for position, (call_id, _, _) in enumerate(calls)}
    recovered = chunks[-1].tool_calls or []
    assert [call.index for call in recovered] == [positions[call.id] for call in recovered]


@pytest.mark.asyncio
async def test_stream_without_closing_event_saves_no_items():
    received = []
    with pytest.raises(ResponsesStreamInterruptedError) as error:
        stream = _transport(_TEXT_DELTAS + [_done(_MESSAGE, 0)]).stream_response(
            body=build_request_body(model=_MODEL, messages="Hello."), access_token="token"
        )
        async for chunk in stream:
            received.append(chunk)

    assert received and all(chunk.metadata == {} for chunk in received)
    assert error.value.partial.content == "Hi"
    assert error.value.partial.metadata == {}


class _AccountLogin:
    def resolve_access_token(self, *, force_refresh: bool = False) -> str:
        return "access-token"


_CLIENTS = [
    pytest.param(
        {"client_provider": "OpenAI", "api_key": "mock-api-key", "api_base": "http://localhost:8000/v1"},
        {"provider": "openai", "host": "localhost:8000"},
        id="self_hosted",
    ),
    pytest.param(
        {"client_provider": "OpenAIAccount", "api_base": DEFAULT_OPENAI_ACCOUNT_BASE_URL,
         "openai_account_auth_manager": _AccountLogin()},
        {"provider": "openaiaccount", "host": "chatgpt.com"},
        id="chatgpt_login_by_provider",
    ),
    # The same login set up the other way saves the same origin, as it gets the same rules row.
    pytest.param(
        {"client_provider": "OpenAI", "auth_mode": "openai_account_oauth", "api_base": DEFAULT_OPENAI_ACCOUNT_BASE_URL,
         "openai_account_auth_manager": _AccountLogin()},
        {"provider": "openaiaccount", "host": "chatgpt.com"},
        id="chatgpt_login_by_auth_mode",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(("client", "origin"), _CLIENTS)
async def test_model_clients_save_where_the_reply_came_from(fake_model_server, client, origin, stream):
    fake_model_server.add_reply(text="Hi")
    model = Model(
        ModelClientConfig(api_mode="responses", verify_ssl=False, **client),
        ModelRequestConfig(model=_MODEL),
    )

    reply = await model.invoke("Hello.") if not stream else _merged([chunk async for chunk in model.stream("Hello.")])

    saved = reply.metadata["responses_items"]
    assert saved["origin"] == {**origin, "model": _MODEL}
    assert saved["items"] == [{"type": "message", "role": "assistant", "status": "completed"}]


def test_chat_sends_a_plain_dict_history_without_what_agent_core_stored_on_a_reply():
    question = {"role": "user", "content": "Hello."}
    # A stored reply dumped with model_dump(): its response fields, and saved items in its metadata.
    stored = {"response_id": "resp_1", "response_model": _MODEL, "provider_metadata": {"status": "completed"},
              "provider_content": {"output": []}}
    reply = {"role": "assistant", "content": "Hi", "metadata": {**_saved(_REASONING), "transient": True}, **stored}
    before = copy.deepcopy(reply)

    sent = BaseModelClient._convert_messages_to_dict([question, reply])

    assert sent == [question, {"role": "assistant", "content": "Hi", "metadata": {"transient": True}}]
    assert reply == before


@pytest.mark.parametrize(("saved", "summary"), [
    pytest.param({**_saved(_REASONING)["responses_items"], "version": 2}, {"version": 2, "count": 1},
                 id="later_version"),
    pytest.param("gAAAA-sealed", {"version": None, "count": 0}, id="damaged"),
])
def test_traces_show_only_the_version_and_count_of_a_value_they_do_not_know(saved, summary):
    metadata = {"responses_items": saved, "transient": True}

    assert reply_items_summary(metadata) == {"responses_items": summary, "transient": True}


_LOOKUP = {"type": "function", "name": "lookup_code", "description": "Stock code.", "parameters": {"type": "object"}}


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(("client", "noted"), [
    pytest.param({"client_provider": "OpenAI", "api_key": "mock-api-key", "api_base": "https://api.openai.com/v1"},
                 True, id="openai"),
    pytest.param(_CLIENTS[1].values[0], True, id="chatgpt_login"),
    pytest.param(_CLIENTS[0].values[0], False, id="self_hosted"),
])
async def test_reply_saves_how_its_request_sent_tools(fake_model_server, client, noted, stream):
    """Where tools may be announced mid-task, the reply notes its request's tools; the next request builds on it."""
    fake_model_server.add_reply(text="Hi")
    model = Model(
        ModelClientConfig(api_mode="responses", verify_ssl=False, **client),
        ModelRequestConfig(model=_MODEL),
    )

    if stream:
        chunks = [chunk async for chunk in model.stream("Hello.", tools=[_LOOKUP])]
        reply = _merged(chunks)
        assert [bool(chunk.metadata) for chunk in chunks] == [False] * (len(chunks) - 1) + [True]
    else:
        reply = await model.invoke("Hello.", tools=[_LOOKUP])

    digest = hashlib.sha256(
        json.dumps([_LOOKUP], sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    note = {"top": ["lookup_code"], "announced": [], "count": 1, "digest": digest}
    assert reply.metadata["responses_items"].get("tool_layout") == (note if noted else None)
