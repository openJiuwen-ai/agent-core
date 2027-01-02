# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Responses mode must keep ready-made Responses items and native image and file parts."""

from __future__ import annotations

import base64
import json

import httpx
import pytest

from openjiuwen.core.foundation.llm import (
    Model,
    ModelClientConfig,
    ModelRequestConfig,
    SystemMessage,
    ToolCall,
    UserMessage,
)
from openjiuwen.core.foundation.llm.model_clients.openai_account_model_client import DEFAULT_OPENAI_ACCOUNT_BASE_URL
from openjiuwen.core.foundation.llm.utils.responses_transport import OpenAIAccountResponsesTransport
from openjiuwen.core.foundation.llm.utils.responses_utils import build_request_body, convert_messages
from tests.unit_tests.fixtures.tiny_pdf import tiny_pdf

_DATA_URL = "data:image/png;base64,iVBORw0KGgo="
_REASONING = {
    "type": "reasoning",
    "id": "rs_1",
    "summary": [{"type": "summary_text", "text": "Add the numbers."}],
    "encrypted_content": "gAAAA-sealed",
}
_CALL = {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "add", "arguments": '{"a":2,"b":2}'}
_OUTPUT = {"type": "function_call_output", "call_id": "call_1", "output": "4"}
_REFERENCE = {"type": "item_reference", "id": "msg_9"}
_ANSWER = {
    "type": "message",
    "role": "assistant",
    "id": "msg_1",
    "status": "completed",
    "phase": "final_answer",
    "content": [{"type": "output_text", "text": "It is 4.", "annotations": []}],
}
# A whole PDF: one that can't be read goes as a note.
_PDF_URL = "data:application/pdf;base64," + base64.b64encode(tiny_pdf("Q3 report")).decode()
_PDF = {"type": "input_file", "filename": "report.pdf", "file_data": _PDF_URL}
_RESPONSES_SSE = (
    "event: response.output_text.delta\n"
    'data: {"delta":"ok"}\n\n'
    "event: response.completed\n"
    'data: {"response":{"id":"resp-1","status":"completed",'
    '"usage":{"input_tokens":1,"output_tokens":1,"total_tokens":2}}}\n\n'
).encode()


class _FakeOpenAIAccountAuthManager:
    """Stands in for the ChatGPT-login token store."""

    def resolve_access_token(self, *, force_refresh: bool = False) -> str:
        return "fake-access-token"


def _user_content(content) -> list[dict]:
    _, inputs = convert_messages([UserMessage(content=content)])
    assert len(inputs) == 1
    assert inputs[0]["role"] == "user"
    return inputs[0]["content"]


def test_ready_made_items_are_copied_in_place():
    instructions, inputs = convert_messages([
        SystemMessage(content="Be brief."),
        UserMessage(content="What is 2+2?"),
        _REASONING,
        _CALL,
        _OUTPUT,
        _REFERENCE,
        UserMessage(content="Thanks."),
    ])

    assert instructions == "Be brief."
    assert inputs == [
        {"role": "user", "content": [{"type": "input_text", "text": "What is 2+2?"}]},
        _REASONING,
        _CALL,
        _OUTPUT,
        _REFERENCE,
        {"role": "user", "content": [{"type": "input_text", "text": "Thanks."}]},
    ]


def test_any_item_type_is_copied():
    """A dict with a ``type`` and no ``role`` is a Responses item, whatever the type."""
    item = {"type": "web_search_call", "id": "ws_1", "status": "completed"}

    _, inputs = convert_messages([UserMessage(content="Search."), item])

    assert inputs[1] == item


def test_empty_role_key_is_left_out_of_an_item():
    """``role: None`` or an empty ``role`` on a typed dict is not sent: a strict provider would refuse it."""
    _, inputs = convert_messages([
        {"role": None, "type": "reasoning", "id": "rs_1", "summary": []},
        {"role": "", "type": "item_reference", "id": "msg_9"},
    ])

    assert inputs == [{"type": "reasoning", "id": "rs_1", "summary": []}, {"type": "item_reference", "id": "msg_9"}]


def test_responses_message_items_are_copied_unchanged():
    """A ``message`` item with Responses parts keeps its ``id``, ``status``, ``phase`` and ``annotations``."""
    question = {
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": "What is 2+2?"}, {"type": "input_image", "image_url": _DATA_URL}],
    }

    _, inputs = convert_messages([question, _ANSWER, UserMessage(content="Thanks.")])

    assert inputs == [question, _ANSWER, {"role": "user", "content": [{"type": "input_text", "text": "Thanks."}]}]


def test_dict_with_a_role_is_still_read_as_a_message():
    """Chat-style messages are converted: no ``type``, string content, Chat parts, or a part not sent yet."""
    _, inputs = convert_messages([
        {"role": "user", "content": "Hi"},
        {"type": "message", "role": "user", "content": "Hi again"},
        {"type": "message", "role": "user", "content": [{"type": "text", "text": "And again"}]},
        {
            "type": "message",
            "role": "user",
            "content": [
                {"type": "input_text", "text": "Listen."},
                {"type": "input_audio", "input_audio": {"data": "UklGRg==", "format": "wav"}},
            ],
        },
    ])

    assert inputs == [
        {"role": "user", "content": [{"type": "input_text", "text": "Hi"}]},
        {"role": "user", "content": [{"type": "input_text", "text": "Hi again"}]},
        {"role": "user", "content": [{"type": "input_text", "text": "And again"}]},
        {"role": "user", "content": [{"type": "input_text", "text": "Listen."}]},
    ]


@pytest.mark.parametrize(("tool_call", "item_id"), [
    pytest.param(ToolCall(id="call_1", type="function", name="f", arguments="{}", response_item_id="fc_1"), "fc_1",
                 id="saved_item_id"),
    pytest.param(ToolCall(id="call_1", type="function", name="f", arguments="{}"), None, id="call_id_only"),
    pytest.param({"id": "call_1", "type": "function", "function": {"name": "f", "arguments": "{}"}}, None,
                 id="chat_dict"),
    pytest.param({"id": "call_1", "response_item_id": "fc_1", "name": "f", "arguments": "{}"}, "fc_1",
                 id="dumped_tool_call"),
])
def test_a_replayed_tool_call_sends_an_item_id_only_when_it_is_a_real_one(tool_call, item_id):
    """OpenAI refuses a ``function_call`` item id that doesn't start with ``fc``; the field is optional."""
    reply = {"role": "assistant", "content": "", "tool_calls": [tool_call]}

    _, items = convert_messages([{"role": "user", "content": "Hi"}, reply])

    assert items[-1].get("id") == item_id
    assert items[-1]["call_id"] == "call_1"


def test_request_body_keeps_ready_made_items():
    body = build_request_body(
        model="gpt-5.6-luna",
        messages=[UserMessage(content="What is 2+2?"), _REASONING, _CALL, _OUTPUT],
    )

    assert body["input"][1:] == [_REASONING, _CALL, _OUTPUT]


def test_input_image_parts_are_kept_unchanged():
    by_url = {"type": "input_image", "image_url": "https://example.com/a.png", "detail": "high"}
    by_file = {"type": "input_image", "file_id": "file-1"}

    parts = _user_content([{"type": "text", "text": "Look."}, by_url, by_file])

    assert parts == [{"type": "input_text", "text": "Look."}, by_url, by_file]


def test_input_file_parts_are_kept_unchanged():
    by_url = {"type": "input_file", "file_url": "https://example.com/report.pdf"}
    by_file = {"type": "input_file", "file_id": "file-1"}

    parts = _user_content([{"type": "text", "text": "Summarise."}, _PDF, by_url, by_file])

    assert parts == [{"type": "input_text", "text": "Summarise."}, _PDF, by_url, by_file]


def test_agent_core_image_part_becomes_input_image():
    """Tools and client tools write images as ``{"type": "image", "data_url": ...}``."""
    parts = _user_content([{
        "type": "image",
        "source": "read_file",
        "source_path": "chart.png",
        "mime_type": "image/png",
        "data_url": _DATA_URL,
    }])

    assert parts == [{"type": "input_image", "image_url": _DATA_URL}]


def test_agent_core_image_source_forms_become_input_image():
    parts = _user_content([
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="}},
        {"type": "image", "source": {"type": "url", "url": "https://example.com/a.png"}},
    ])

    assert parts == [
        {"type": "input_image", "image_url": _DATA_URL},
        {"type": "input_image", "image_url": "https://example.com/a.png"},
    ]


def test_agent_core_image_part_without_an_image_is_dropped():
    """An image part without usable image data is dropped rather than sent half-formed."""
    parts = _user_content([
        {"type": "text", "text": "Hi"},
        {"type": "image", "source": "read_file"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": ""}},
    ])

    assert parts == [{"type": "input_text", "text": "Hi"}]


def test_native_parts_keep_their_place_between_text():
    parts = _user_content([
        {"type": "text", "text": "Read this"},
        _PDF,
        {"type": "text", "text": "and compare it"},
        {"type": "text", "text": " with this."},
        {"type": "image", "data_url": _DATA_URL},
    ])

    assert parts == [
        {"type": "input_text", "text": "Read this"},
        _PDF,
        {"type": "input_text", "text": "and compare it with this."},
        {"type": "input_image", "image_url": _DATA_URL},
    ]


def _model_with_mock_server(client_kind: str, handler) -> Model:
    """A Responses model whose HTTP calls go to ``handler``: the API-key or the ChatGPT-login client."""
    transport = OpenAIAccountResponsesTransport(transport=httpx.MockTransport(handler))
    if client_kind == "chatgpt_login":
        return Model(
            ModelClientConfig(
                client_provider="OpenAIAccount",
                api_key="",
                api_base=DEFAULT_OPENAI_ACCOUNT_BASE_URL,
                verify_ssl=False,
                openai_account_auth_manager=_FakeOpenAIAccountAuthManager(),
                openai_account_transport=transport,
            ),
            ModelRequestConfig(model="gpt-5.6-luna"),
        )
    model = Model(
        ModelClientConfig(
            client_provider="OpenAI",
            api_key="sk-test",
            api_base="https://openrouter.ai/api/v1",
            api_mode="responses",
            verify_ssl=False,
        ),
        ModelRequestConfig(model="gpt-5.6-luna"),
    )
    model._client._make_responses_transport = lambda **_: transport
    return model


@pytest.mark.parametrize("client_kind", ["api_key", "chatgpt_login"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.asyncio
async def test_model_sends_ready_made_items_and_native_parts(client_kind, stream):
    """End to end through ``Model.invoke`` and ``Model.stream``, with both Responses clients."""
    sent_bodies: list[dict] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        sent_bodies.append(json.loads(request.content.decode()))
        return httpx.Response(200, content=_RESPONSES_SSE, headers={"content-type": "text/event-stream"})

    model = _model_with_mock_server(client_kind, handler)
    messages = [
        UserMessage(content=[{"type": "text", "text": "What is in the file?"}, _PDF]),
        _REASONING,
        _CALL,
        _OUTPUT,
        _ANSWER,
    ]

    if stream:
        async for _ in model.stream(messages):
            pass
    else:
        await model.invoke(messages)

    assert len(sent_bodies) == 1
    assert sent_bodies[0]["input"] == [
        {"role": "user", "content": [{"type": "input_text", "text": "What is in the file?"}, _PDF]},
        _REASONING,
        _CALL,
        _OUTPUT,
        _ANSWER,
    ]
