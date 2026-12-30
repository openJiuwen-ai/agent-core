# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""init_model must forward reasoning / extra_body into ModelRequestConfig, and api_mode into the client config."""

from __future__ import annotations

import json

import httpx
import pytest

from openjiuwen.core.foundation.llm import init_model
from openjiuwen.core.foundation.llm.model_clients.openai_model_client import OpenAIModelClient
from openjiuwen.core.foundation.llm.model_clients.responses_model_client import ResponsesModelClient
from openjiuwen.core.foundation.llm.schema.config import LLMApiMode, ModelClientConfig, ModelRequestConfig
from openjiuwen.core.foundation.llm.utils.responses_utils import (
    build_request_body,
    expand_nested_extra_body,
)


def test_init_model_folds_thinking_fields_into_extra_body() -> None:
    model = init_model(
        provider="OpenAI",
        model_name="test-model",
        api_key="sk-test",
        api_base="https://example.invalid/v1",
        reasoning_effort="max",
        extra_body={"thinking": {"type": "enabled"}},
        enable_thinking=True,
    )
    extras = model.model_config.model_extra or {}
    assert extras.get("reasoning_effort") == "max"
    assert extras.get("extra_body") == {
        "thinking": {"type": "enabled"},
        "enable_thinking": True,
    }
    assert "enable_thinking" not in extras
    # top_p is not passed, so the factory forwards it as-is and it stays unset.
    assert model.model_config.top_p is None


def test_expand_nested_extra_body_flattens_one_level() -> None:
    assert expand_nested_extra_body(None) == {}
    assert expand_nested_extra_body(
        {
            "extra_body": {"thinking": {"type": "enabled"}},
            "reasoning_effort": "max",
        }
    ) == {
        "thinking": {"type": "enabled"},
        "reasoning_effort": "max",
    }
    # Outer keys win over nested keys on conflict.
    assert expand_nested_extra_body(
        {
            "extra_body": {"thinking": {"type": "disabled"}, "keep": 1},
            "thinking": {"type": "enabled"},
        }
    ) == {
        "keep": 1,
        "thinking": {"type": "enabled"},
    }


def test_build_request_body_places_thinking_at_root() -> None:
    body = build_request_body(
        model="gpt-test",
        messages="hello",
        include_reasoning_encrypted_content=False,
        extra_body={
            "extra_body": {"thinking": {"type": "enabled"}},
            "reasoning_effort": "max",
        },
    )
    assert body["thinking"] == {"type": "enabled"}
    assert body["reasoning_effort"] == "max"
    assert "extra_body" not in body


def test_openai_responses_request_body_flattens_config_extra_body() -> None:
    client = ResponsesModelClient(
        ModelRequestConfig(
            model="gpt-test",
            extra_body={"top_k": 20},
            service_tier="flex",
        ),
        ModelClientConfig(
            client_provider="OpenAI",
            api_key="sk-test",
            api_base="https://example.invalid/v1",
            verify_ssl=False,
        ),
    )
    body = client._build_responses_request_body(
        messages="hello",
        tools=None,
        temperature=None,
        top_p=None,
        model=None,
        max_tokens=None,
        stop=None,
    )
    assert body["top_k"] == 20
    assert body["service_tier"] == "flex"
    assert "extra_body" not in body


def test_move_openai_extra_body_extensions_moves_enable_thinking() -> None:
    params = {
        "model": "gpt-test",
        "messages": [{"role": "user", "content": "hi"}],
        "enable_thinking": True,
        "extra_body": {"thinking": {"type": "enabled"}},
    }
    OpenAIModelClient._move_openai_extra_body_extensions(params)
    assert "enable_thinking" not in params
    assert params["extra_body"] == {
        "thinking": {"type": "enabled"},
        "enable_thinking": True,
    }


def test_chat_params_from_init_model_keep_enable_thinking_in_extra_body() -> None:
    model = init_model(
        provider="OpenAI",
        model_name="test-model",
        api_key="sk-test",
        api_base="https://example.invalid/v1",
        enable_thinking=True,
        extra_body={"thinking": {"type": "enabled"}},
    )
    client = model._client
    assert isinstance(client, OpenAIModelClient)

    params = client._build_request_params(
        messages=[{"role": "user", "content": "hi"}],
        tools=None,
        temperature=None,
        top_p=None,
        model=None,
        stop=None,
        max_tokens=None,
        stream=False,
    )
    client._move_openai_extra_body_extensions(params)

    assert "enable_thinking" not in params
    assert params["extra_body"]["enable_thinking"] is True
    assert params["extra_body"]["thinking"] == {"type": "enabled"}


_RESPONSES_SSE = (
    "event: response.completed\n"
    'data: {"response":{"id":"resp-1","status":"completed","output":[]}}\n\n'
).encode()


@pytest.mark.asyncio
async def test_init_model_api_mode_sends_to_responses_without_a_stray_field() -> None:
    """``api_mode`` chooses the client: it used to land in the request extras and reach the provider."""
    model = init_model(
        provider="OpenRouter",
        model_name="test-model",
        api_key="sk-test",
        api_base="https://openrouter.example/api/v1",
        api_mode="responses",
    )
    assert model.model_client_config.api_mode == LLMApiMode.Responses
    assert "api_mode" not in (model.model_config.model_extra or {})
    assert isinstance(model._client, ResponsesModelClient)

    sent: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, content=_RESPONSES_SSE, headers={"content-type": "text/event-stream"})

    build_transport = model._client._make_responses_transport

    def make_transport(*, timeout):
        transport = build_transport(timeout=timeout)
        transport._transport = httpx.MockTransport(handler)
        return transport

    model._client._make_responses_transport = make_transport
    await model.invoke("hello")

    assert [str(request.url) for request in sent] == ["https://openrouter.example/api/v1/responses"]
    assert "api_mode" not in json.loads(sent[0].content)


def test_init_model_without_api_mode_stays_on_chat() -> None:
    model = init_model(
        provider="OpenAI",
        model_name="test-model",
        api_key="sk-test",
        api_base="https://example.invalid/v1",
    )
    assert model.model_client_config.api_mode is None
    assert type(model._client) is OpenAIModelClient
