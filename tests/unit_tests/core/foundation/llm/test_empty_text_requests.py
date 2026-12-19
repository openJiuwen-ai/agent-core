# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Provider-boundary regressions for empty content and semantic results."""
import copy
from types import SimpleNamespace

import pytest

from openjiuwen.core.foundation.llm.schema.message import AssistantMessage, UserMessage, ToolMessage
from openjiuwen.core.foundation.llm.schema.config import ModelClientConfig, ModelRequestConfig
from openjiuwen.core.foundation.llm.model_clients.openai_model_client import OpenAIModelClient
from openjiuwen.core.foundation.llm.utils.request_sanitizer import (
    EMPTY_MESSAGE_TEXT, EMPTY_MODEL_RESULT_TEXT, EMPTY_TOOL_RESULT_TEXT,
    normalize_model_messages, sanitize_chat_request, sanitize_message_content,
)
from openjiuwen.core.foundation.llm.utils.responses_utils import build_request_body
from tests.unit_tests.core.foundation.llm.test_anthropic_model_client import _make_client as anthropic_client
from tests.unit_tests.core.foundation.llm.test_openai_model_client import _make_client as openai_client


def _build(backend, messages, stream=False):
    if backend == "responses":
        return build_request_body(model="fixture", messages=messages)
    client = anthropic_client() if backend == "anthropic" else openai_client()
    build = client._build_anthropic_params if backend == "anthropic" else client._build_request_params
    return build(messages=messages, tools=None, temperature=None, top_p=None,
                 model=None, stop=None, max_tokens=128, stream=stream)


@pytest.mark.parametrize("backend", ["chat", "anthropic", "responses"])
@pytest.mark.parametrize("empty", [None, "", " \n\t", []])
@pytest.mark.parametrize("stream", [False, True])
def test_actual_builders_preserve_empty_model_and_tool_turns(backend, empty, stream):
    messages = [
        {"role": "user", "content": "fixture"},
        {"role": "assistant", "content": empty},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "call1", "type": "function",
         "function": {"name": "fixture", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call1", "content": empty},
    ]
    before = copy.deepcopy(messages)
    body = _build(backend, messages, stream)
    if backend == "anthropic":
        assert body["messages"][1]["content"] == [{"type": "text", "text": EMPTY_MODEL_RESULT_TEXT}]
        assert body["messages"][2]["content"][0]["type"] == "tool_use"
        result = body["messages"][3]["content"][0]
        assert result["tool_use_id"] == "call1"
        assert result["content"] in (EMPTY_TOOL_RESULT_TEXT, [{"type": "text", "text": EMPTY_TOOL_RESULT_TEXT}])
    elif backend == "chat":
        assert body["messages"][1]["content"] in (EMPTY_MODEL_RESULT_TEXT, [{"type": "text", "text": EMPTY_MODEL_RESULT_TEXT}])
        assert body["messages"][2]["content"] is None
        assert body["messages"][3]["tool_call_id"] == "call1"
        assert body["messages"][3]["content"] in (EMPTY_TOOL_RESULT_TEXT, [{"type": "text", "text": EMPTY_TOOL_RESULT_TEXT}])
    else:
        outputs = [item for item in body["input"] if item.get("type") == "function_call_output"]
        assert outputs[0]["call_id"] == "call1"
        assert outputs[0]["output"] == EMPTY_TOOL_RESULT_TEXT
        assert any(item.get("content") == [{"type": "output_text", "text": EMPTY_MODEL_RESULT_TEXT}]
                   for item in body["input"])
    assert messages == before


def test_filter_only_text_content_not_tool_inputs_or_signed_thinking():
    opaque = {"type": "thinking", "thinking": "", "signature": "signed-value"}
    tool = {"type": "tool_use", "id": "call1", "name": "fixture",
            "input": {"type": "text", "text": "", "null": None, "zero": 0, "false": False}}
    image = {"type": "image", "source": {"type": "base64", "data": "fixture", "media_type": "image/png"}}
    messages = [{"role": "assistant", "content": [
        {"type": "text"}, {"type": "text", "text": None}, {"type": "text", "text": " \n"},
        opaque, tool, image, {"type": "text", "text": "  valid text  "},
    ]}]
    before = copy.deepcopy(messages)
    result = normalize_model_messages(messages)
    assert result[0]["content"] == [opaque, tool, image, {"type": "text", "text": "  valid text  "}]
    assert messages == before
    assert normalize_model_messages(result) == result


@pytest.mark.parametrize("error,note", [(True, "Tool failed"), (False, "Tool succeeded"), (None, "unspecified")])
def test_nested_empty_results_retain_status_and_pairing(error, note):
    block = {"type": "tool_result", "tool_use_id": "call1", "content": [{"type": "text", "text": ""}]}
    if error is not None:
        block["is_error"] = error
    params = {"messages": [{"role": "user", "content": [block]}]}
    result = sanitize_message_content(params, anthropic=True)
    rendered = result["messages"][0]["content"][0]
    assert rendered["tool_use_id"] == "call1"
    assert rendered.get("is_error") is error
    assert note in rendered["content"][0]["text"]
    assert params["messages"][0]["content"][0]["content"][0]["text"] == ""


def test_extra_body_overrides_and_cache_anchors_are_also_sanitized():
    params = {"messages": [{"role": "user", "content": "ok"}], "extra_body": {
        "messages": [{"role": "user", "content": [{"type": "text", "text": "", "cache_control": {"type": "ephemeral"}},
                      {"type": "text", "text": "actual input"}]}], "business_input": {"text": ""}}}
    result = sanitize_chat_request(params)
    assert result["extra_body"]["messages"][0]["content"] == [{"type": "text", "text": "actual input"}]
    assert result["extra_body"]["business_input"] == {"text": ""}
    assert sanitize_chat_request(result) == result
    assert sanitize_chat_request({"messages": []})["messages"] == []  # KV management request


@pytest.mark.parametrize("text", ["", None, " \n"])
def test_bad_replay_text_does_not_override_valid_plain_body(text):
    message = AssistantMessage(content="valid body", metadata={"anthropic_content_blocks": [{"type": "text", "text": text}]})
    result = _build("anthropic", [UserMessage(content="fixture"), message, UserMessage(content="continue")])
    assert result["messages"][1]["content"] == [{"type": "text", "text": "valid body"}]
    assert message.metadata["anthropic_content_blocks"][0]["text"] is text


def test_stream_start_empty_text_does_not_pollute_next_tool_turn():
    client = anthropic_client()
    acc = {}
    client._event_to_chunk(SimpleNamespace(type="content_block_start", index=0,
        content_block=SimpleNamespace(type="text", text="")), acc)
    client._event_to_chunk(SimpleNamespace(type="content_block_stop", index=0), acc)
    client._event_to_chunk(SimpleNamespace(type="content_block_start", index=1,
        content_block=SimpleNamespace(type="tool_use", id="call1", name="fixture", input={})), acc)
    chunk = client._event_to_chunk(SimpleNamespace(type="content_block_stop", index=1), acc)
    message = AssistantMessage(content="", metadata=chunk.metadata, tool_calls=chunk.tool_calls)
    result = _build("anthropic", [UserMessage(content="fixture"), message,
                                 ToolMessage(content="result", tool_call_id="call1")])
    assert result["messages"][1]["content"] == [{"type": "tool_use", "id": "call1", "name": "fixture", "input": {}}]


def test_empty_user_history_and_empty_system_blocks_get_safe_wire_forms():
    result = sanitize_message_content({"messages": [{"role": "user"}],
        "system": [{"type": "text", "text": ""}]}, anthropic=True)
    assert result["messages"][0]["content"] == EMPTY_MESSAGE_TEXT
    assert "system" not in result


def test_responses_override_filters_text_but_preserves_encrypted_reasoning_and_calls():
    reason = {"type": "reasoning", "id": "rs_1", "encrypted_content": "opaque"}
    call = {"type": "function_call", "call_id": "call1", "name": "fixture", "arguments": '{"text":""}'}
    source = [reason, call, {"type": "function_call_output", "call_id": "call1", "output": None},
              {"role": "user", "content": [{"type": "input_text", "text": None},
               {"type": "input_image", "image_url": "https://fixture.invalid/image.png"}]},
              {"role": "assistant", "content": [{"type": "output_text", "text": ""}]}]
    body = build_request_body(model="fixture", messages="ignored", extra_body={"input": source})
    assert body["input"][:2] == [reason, call]
    assert body["input"][2]["output"] == EMPTY_TOOL_RESULT_TEXT
    assert body["input"][3]["content"] == [{"type": "input_image", "image_url": "https://fixture.invalid/image.png"}]
    assert body["input"][4]["content"] == [{"type": "output_text", "text": EMPTY_MODEL_RESULT_TEXT}]
    assert source[2]["output"] is None


def test_openrouter_cache_does_not_leave_empty_text_on_tool_only_assistant():
    client = OpenAIModelClient(ModelRequestConfig(model="anthropic/claude-sonnet-4"),
        ModelClientConfig(client_provider="OpenAI", endpoint_profile="openrouter",
                          api_key="fixture", api_base="https://openrouter.ai/api/v1"))
    messages = [{"role": "user", "content": "fixture"},
                {"role": "assistant", "content": None, "tool_calls": [{"id": "call1", "type": "function",
                 "function": {"name": "fixture", "arguments": "{}"}}]}]
    body = client._build_request_params(messages=messages, tools=None, temperature=None, top_p=None,
                                       model=None, stop=None, max_tokens=128, stream=True)
    assert body["messages"][1]["content"] is None
    assert body["messages"][1]["tool_calls"] == messages[1]["tool_calls"]
    assert body["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert messages[1]["content"] is None
