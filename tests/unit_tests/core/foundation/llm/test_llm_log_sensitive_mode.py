# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Model client logs leave out conversation content in sensitive mode."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from openai.types.chat import ChatCompletion

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.common.security.user_config import UserConfig
from openjiuwen.core.foundation.llm import Model, ModelClientConfig, ModelRequestConfig
from openjiuwen.core.foundation.llm.model_clients.openai_model_client import OpenAIModelClient
from openjiuwen.core.foundation.llm.model_clients.responses_model_client import ResponsesModelClient
from openjiuwen.core.foundation.llm.utils.responses_transport import OpenAIAccountResponsesTransport

_PROMPT = "PROMPT-SENTINEL"
_ANSWER = "ANSWER-SENTINEL"
_TOOL = "tool_sentinel"
_TOOLS = [{"type": "function", "function": {"name": _TOOL, "parameters": {"type": "object"}}}]
_OPENAI_LOGGER = "openjiuwen.core.foundation.llm.model_clients.openai_model_client.llm_logger"
_RESPONSES_LOGGER = "openjiuwen.core.foundation.llm.model_clients.responses_model_client.llm_logger"
_MODEL_LOGGER = "openjiuwen.core.foundation.llm.model.llm_logger"


def _config(**extra) -> ModelClientConfig:
    return ModelClientConfig(
        client_provider="OpenAI",
        api_key="mock-api-key",
        api_base="https://llm.invalid/v1",
        verify_ssl=False,
        **extra,
    )


def _completion() -> ChatCompletion:
    return ChatCompletion.model_validate(
        {
            "id": "c",
            "object": "chat.completion",
            "created": 0,
            "model": "mock-model",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": _ANSWER}, "finish_reason": "stop"}],
        }
    )


class _EchoParser:
    async def parse(self, content: str) -> str:
        return content


def _assert_content(logged: str, sensitive: bool, *expected: str) -> None:
    for text in expected:
        assert (text in logged) is not sensitive, f"{text} logged={text in logged}, sensitive={sensitive}"


@pytest.fixture(params=[True, False], ids=["sensitive", "plain"])
def sensitive(request):
    with patch.object(UserConfig, "is_sensitive", return_value=request.param):
        yield request.param


@pytest.mark.asyncio
async def test_chat_invoke_success_log(sensitive) -> None:
    client = OpenAIModelClient(ModelRequestConfig(model="mock-model"), _config())
    sdk = AsyncMock()
    sdk.chat.completions.create = AsyncMock(return_value=_completion())

    with patch.object(client, "_create_async_openai_client", return_value=sdk), patch(_OPENAI_LOGGER) as logger:
        await client.invoke(_PROMPT, tools=_TOOLS, output_parser=_EchoParser())

    _assert_content(repr(logger.method_calls), sensitive, _PROMPT, _ANSWER, _TOOL)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["invoke", "stream"])
async def test_chat_failure_log(sensitive, stream) -> None:
    client = OpenAIModelClient(ModelRequestConfig(model="mock-model"), _config())
    sdk = AsyncMock()
    sdk.chat.completions.create = AsyncMock(side_effect=RuntimeError("connection refused"))

    with patch.object(client, "_create_async_openai_client", return_value=sdk), patch(_OPENAI_LOGGER) as logger:
        with pytest.raises(BaseError):
            if stream:
                async for _ in client.stream(_PROMPT, tools=_TOOLS):
                    pass
            else:
                await client.invoke(_PROMPT, tools=_TOOLS)

    logged = repr(logger.method_calls)
    assert "connection refused" in logged
    _assert_content(logged, sensitive, _PROMPT, _TOOL)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 500], ids=["success", "failure"])
async def test_responses_invoke_log(sensitive, status, monkeypatch) -> None:
    events = (
        "event: response.output_text.delta\n"
        f'data: {{"delta":"{_ANSWER}"}}\n\n'
        "event: response.completed\n"
        'data: {"response":{"id":"resp-1","status":"completed"}}\n\n'
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        if status == 200:
            return httpx.Response(200, content=events, headers={"content-type": "text/event-stream"})
        return httpx.Response(status, json={"error": {"message": "server down"}})

    monkeypatch.setattr(
        ResponsesModelClient,
        "_make_responses_transport",
        lambda self, *, timeout: OpenAIAccountResponsesTransport(transport=httpx.MockTransport(handler)),
    )
    client = ResponsesModelClient(ModelRequestConfig(model="mock-model"), _config(api_mode="responses", max_retries=0))

    with patch(_RESPONSES_LOGGER) as logger:
        if status == 200:
            await client.invoke(_PROMPT, tools=_TOOLS)
        else:
            with pytest.raises(BaseError):
                await client.invoke(_PROMPT, tools=_TOOLS)

    expected = [_PROMPT, _TOOL] + ([_ANSWER] if status == 200 else [])
    _assert_content(repr(logger.method_calls), sensitive, *expected)


@pytest.mark.asyncio
async def test_model_stream_timeout_log(sensitive) -> None:
    async def stalled(**kwargs):
        await asyncio.sleep(1)
        yield None

    model = Model(
        model_client_config=_config(stream_first_chunk_timeout=0.01),
        model_config=ModelRequestConfig(model="mock-model"),
    )
    model._client.stream = stalled

    with patch(_MODEL_LOGGER) as logger:
        with pytest.raises(BaseError):
            async for _ in model.stream(messages=_PROMPT, tools=_TOOLS):
                pass

    logged = repr(logger.method_calls)
    assert "LLM stream timeout" in logged
    _assert_content(logged, sensitive, _TOOL)
