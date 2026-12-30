# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise request encoding with the real SDK and an in-memory HTTP transport."""

import json
from copy import deepcopy

import httpx
import pytest

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.llm import (
    ModelClientConfig,
    ModelRequestConfig,
    ToolMessage,
    apply_reasoning_plan,
    build_chat_effort_plan,
)
from openjiuwen.core.foundation.llm.model_clients.openai_model_client import OpenAIModelClient


@pytest.fixture
def request_client(monkeypatch):
    requests = []
    clients = []
    original_init = httpx.AsyncClient.__init__
    response_status = [200]

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        if response_status[0] == 0:
            return httpx.Response(200, text="invalid JSON", headers={"content-type": "application/json"})
        if response_status[0] != 200:
            return httpx.Response(response_status[0], json={"error": {"message": "provider failed"}})
        if body.get("stream"):
            chunk = {
                "id": "chat-test",
                "object": "chat.completion.chunk",
                "created": 0,
                "model": "test-model",
                "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}],
            }
            return httpx.Response(
                200,
                text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n",
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(
            200,
            json={
                "id": "chat-test",
                "object": "chat.completion",
                "created": 0,
                "model": "test-model",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            },
        )

    def init_with_transport(client, *args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        kwargs.pop("proxy", None)
        original_init(client, *args, **kwargs)
        clients.append(client)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", init_with_transport)
    client = OpenAIModelClient(
        ModelRequestConfig(model="test-model"),
        ModelClientConfig(
            client_provider="OpenAI",
            api_key="mock-api-key",
            api_base="https://example.invalid/v1",
            verify_ssl=False,
            use_shared_llm_http_client=False,
        ),
    )
    yield client, requests, response_status
    assert all(client.is_closed for client in clients)


async def call_model(client, messages, stream, **kwargs):
    if stream:
        return "".join([chunk.content async for chunk in client.stream(messages, **kwargs)])
    return (await client.invoke(messages, **kwargs)).content


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("template", "value", "disabled", "expected"),
    [
        ("openai", "custom_High-1.0", False, {"reasoning_effort": "custom_High-1.0"}),
        ("deepseek", "medium", False, {"thinking": {"type": "enabled"}, "reasoning_effort": "medium"}),
        ("zai", "low", False, {"thinking": {"type": "enabled", "clear_thinking": False}, "reasoning_effort": "low"}),
        ("qwen", "xhigh", False, {"enable_thinking": True, "reasoning_effort": "xhigh"}),
        ("openrouter", "high", False, {"reasoning": {"effort": "high"}}),
        ("together", "max", False, {"reasoning": {"enabled": True}, "reasoning_effort": "max"}),
        ("string-thinking", "high", False, {"thinking": "high"}),
        ("thinking-budget", "4096", False, {"thinking_budget": 4096}),
        ("openai", "minimal", True, {"reasoning_effort": "minimal"}),
        ("deepseek", "disabled", True, {"thinking": {"type": "disabled"}}),
        ("zai", "disabled", True, {"thinking": {"type": "disabled"}}),
        ("qwen", "false", True, {"enable_thinking": False}),
        ("vllm", "false", True, {"chat_template_kwargs": {"enable_thinking": False, "keep": 1}}),
        ("openrouter", "none", True, {"reasoning": {"effort": "none"}}),
        ("together", "false", True, {"reasoning": {"enabled": False}}),
        ("string-thinking", "none", True, {"thinking": "none"}),
    ],
)
async def test_explicit_chat_effort_on_wire(request_client, stream, template, value, disabled, expected):
    client, requests, _ = request_client
    options = {"model": "deepseek-v4-pro", "extra_body": {"provider_option": "keep"}}
    if template == "vllm":
        options["extra_body"]["chat_template_kwargs"] = {"keep": 1}
    client.model_config = ModelRequestConfig(**options)
    assert await call_model(client, "hello", stream) == "ok"

    apply_reasoning_plan(options, build_chat_effort_plan(template, value, disabled=disabled))
    client.model_config = ModelRequestConfig(**options)
    assert await call_model(client, "hello", stream) == "ok"
    baseline, actual = requests
    assert actual["provider_option"] == "keep"
    if template == "vllm":
        assert actual["chat_template_kwargs"]["enable_thinking"] is False
    assert actual == {**baseline, **expected}


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("profile", ["vllm", "openai"])
async def test_explicit_vllm_disable_prevents_automatic_controls_on_wire(request_client, stream, profile):
    client, requests, _ = request_client
    client.model_client_config.endpoint_profile = profile
    params = {"model": "custom-model", "reasoning": {"effort": "high"}, "chat_template_kwargs": {"keep": 1}}
    apply_reasoning_plan(params, build_chat_effort_plan("vllm", "false", disabled=True))
    client.model_config = ModelRequestConfig(**params)

    assert await call_model(client, "hello", stream) == "ok"
    (body,) = requests
    assert body["chat_template_kwargs"] == {"keep": 1, "enable_thinking": False}
    assert {"enable_thinking", "thinking_budget", "reasoning_effort", "reasoning"}.isdisjoint(body)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("override", [False, True])
@pytest.mark.parametrize("direct", [{"template": "keep"}, {"template": "keep", "enable_thinking": True}])
async def test_vllm_merges_top_level_options_on_wire(request_client, stream, override, direct):
    client, requests, _ = request_client
    extra = {"chat_template_kwargs": {"add_generation_prompt": True, "template": "nested"}, "routing": "keep"}
    original = deepcopy(extra)
    params = {"model": "custom-model", "chat_template_kwargs": direct, "extra_body": extra}
    apply_reasoning_plan(params, build_chat_effort_plan("vllm", "false", disabled=True), override=override)
    client.model_config = ModelRequestConfig(**params)
    assert await call_model(client, "hello", stream) == "ok"
    (body,) = requests
    assert body["routing"] == "keep"
    assert body["chat_template_kwargs"] == {
        "template": "keep", "add_generation_prompt": True,
        "enable_thinking": False if override else direct.get("enable_thinking", False),
    }
    assert extra == original


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("message_kind", ["str", "dict", "tool", "multimodal"])
async def test_sanitizes_surrogates_before_http_without_mutating_history(request_client, stream, message_kind):
    client, requests, _ = request_client
    damaged = "风险 🔴 e\u0301 " + json.loads('"\\ud83d"') + " / \udfff \ud83d\udd34"
    expected = "风险 🔴 e\u0301 \ufffd / \ufffd 🔴"
    if message_kind == "str":
        messages = damaged
    elif message_kind == "tool":
        messages = [ToolMessage(content=damaged, tool_call_id="call-test")]
    elif message_kind == "multimodal":
        messages = [{"role": "user", "content": [{"type": "text", "text": damaged}]}]
    else:
        messages = [{"role": "tool", "tool_call_id": "call-test", "content": damaged}]
    original = deepcopy(messages)

    # A checkpoint can replay the same damaged history on a later turn.
    for _ in range(2):
        assert await call_model(client, messages, stream) == "ok"
        assert messages == original
    for body in requests:
        message = body["messages"][0]
        content = message["content"]
        assert (content[0]["text"] if isinstance(content, list) else content) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("bad_value", [object(), float("nan")])
async def test_local_serialization_error_is_parameter_error(request_client, stream, bad_value):
    client, requests, _ = request_client
    with pytest.raises(BaseError) as caught:
        await call_model(client, "hello", stream, extra_body={"provider_option": bad_value})
    assert caught.value.status == StatusCode.MODEL_INVOKE_PARAM_ERROR
    assert isinstance(caught.value.__cause__, (TypeError, ValueError, UnicodeEncodeError))
    assert requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_provider_error_remains_model_call_error(request_client, stream):
    client, requests, response_status = request_client
    response_status[0] = 500
    with pytest.raises(BaseError) as caught:
        await call_model(client, "hello", stream)
    assert caught.value.status == StatusCode.MODEL_CALL_FAILED
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_valid_unicode_is_preserved(request_client):
    client, requests, _ = request_client
    text = "中文 🔴 👨‍👩‍👧‍👦 e\u0301"
    assert await call_model(client, text, False) == "ok"
    assert requests[0]["messages"][0]["content"] == text


@pytest.mark.asyncio
async def test_response_decoding_error_is_not_a_request_parameter_error(request_client):
    client, requests, response_status = request_client
    response_status[0] = 0
    with pytest.raises(BaseError) as caught:
        await call_model(client, "hello", False)
    assert caught.value.status == StatusCode.MODEL_CALL_FAILED
    assert isinstance(caught.value.__cause__, json.JSONDecodeError)
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_nested_tool_call_values_are_repaired(request_client):
    client, requests, _ = request_client
    messages = [
        {
            "role": "assistant",
            "content": None,
            "reasoning_content": "reason \ud83d",
            "tool_calls": [
                {
                    "id": "call-test",
                    "type": "function",
                    "function": {"name": "lookup", "arguments": '{"text":"\udfff"}'},
                }
            ],
        }
    ]
    original = deepcopy(messages)
    assert await call_model(client, messages, False) == "ok"
    sent = requests[0]["messages"][0]
    assert sent["reasoning_content"] == "reason \ufffd"
    assert sent["tool_calls"][0]["function"]["arguments"] == '{"text":"\ufffd"}'
    assert sent["content"] is None
    assert messages == original


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_upstream_sanitizer_repairs_options_and_preserves_pairs(request_client, stream):
    client, requests, _ = request_client
    options = {"provider_option": "\ud83d / \ud83d\udd34", "\udfff": "value"}
    original = deepcopy(options)
    assert await call_model(client, "hello", stream, extra_body=options) == "ok"
    assert requests[0]["provider_option"] == "\ufffd / 🔴"
    assert requests[0]["\ufffd"] == "value"
    assert options == original
