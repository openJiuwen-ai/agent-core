# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""DashScope image, speech and video generation, against a fake dashscope SDK."""

import sys
import types

import pytest

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.llm import ModelClientConfig, ModelRequestConfig, UserMessage
from openjiuwen.core.foundation.llm.model_clients import create_model_client
from openjiuwen.core.foundation.llm.model_clients.openai_model_client import OpenAIModelClient
from openjiuwen.core.foundation.llm.model_clients.responses_model_client import ResponsesModelClient

_API_BASE = "https://dashscope.aliyuncs.com/api/v1"


def _client(endpoint_profile: str = "dashscope") -> OpenAIModelClient:
    return OpenAIModelClient(
        ModelRequestConfig(model="configured-model"),
        ModelClientConfig(
            client_provider="OpenAI",
            endpoint_profile=endpoint_profile,
            api_key="sk-test-key",
            api_base=_API_BASE,
            verify_ssl=False,
        ),
    )


def _fake_dashscope(monkeypatch, response=None, error=None) -> list[dict]:
    """Install a fake dashscope SDK; each call is recorded with the base URL set at that moment."""
    calls: list[dict] = []
    module = types.ModuleType("dashscope")
    module.base_http_api_url = None

    def sdk_class(name):
        def call(**kwargs):
            calls.append({"sdk": name, "base_url": module.base_http_api_url, **kwargs})
            if error is not None:
                raise error
            return response

        return types.SimpleNamespace(call=call)

    module.MultiModalConversation = sdk_class("MultiModalConversation")
    module.VideoSynthesis = sdk_class("VideoSynthesis")
    monkeypatch.setitem(sys.modules, "dashscope", module)
    return calls


def _ok(**fields) -> types.SimpleNamespace:
    return types.SimpleNamespace(status_code=200, **fields)


@pytest.mark.asyncio
async def test_generate_image_sends_configured_key_model_and_base_url(monkeypatch):
    calls = _fake_dashscope(
        monkeypatch,
        _ok(output={"choices": [{"message": {"content": [{"image": "https://example.test/out.png"}]}}]}),
    )

    result = await _client().generate_image(
        [UserMessage(content=[{"text": "a red kite"}, {"image": "https://example.test/ref.png"}])],
        negative_prompt="blurry",
        seed=7,
    )

    assert calls == [{
        "sdk": "MultiModalConversation",
        "base_url": _API_BASE,
        "api_key": "sk-test-key",
        "model": "configured-model",
        "messages": [{"role": "user", "content": [{"text": "a red kite"}, {"image": "https://example.test/ref.png"}]}],
        "result_format": "message",
        "stream": False,
        "size": "1664*928",
        "n": 1,
        "prompt_extend": True,
        "watermark": False,
        "negative_prompt": "blurry",
        "seed": 7,
    }]
    assert result.model == "configured-model"
    assert result.images == ["https://example.test/out.png"]


@pytest.mark.asyncio
async def test_generate_speech_sends_configured_key_model_and_base_url(monkeypatch):
    calls = _fake_dashscope(monkeypatch, _ok(output={"audio": {"url": "https://example.test/speech.wav"}}))

    result = await _client().generate_speech([UserMessage(content="hello")], model="call-model", voice="Ethan")

    assert calls == [{
        "sdk": "MultiModalConversation",
        "base_url": _API_BASE,
        "api_key": "sk-test-key",
        "model": "call-model",
        "text": "hello",
        "voice": "Ethan",
        "language_type": "Auto",
    }]
    assert result.model == "call-model"
    assert result.audio_url == "https://example.test/speech.wav"
    assert result.format == "wav"


@pytest.mark.asyncio
async def test_generate_video_sends_configured_key_model_and_base_url(monkeypatch):
    calls = _fake_dashscope(
        monkeypatch,
        _ok(output={"video_url": "https://example.test/clip.mp4"}, usage={"duration": 10, "size": "1280*720"}),
    )

    result = await _client().generate_video([UserMessage(content="a cat running")], size="1280*720", duration=10)

    assert calls == [{
        "sdk": "VideoSynthesis",
        "base_url": _API_BASE,
        "api_key": "sk-test-key",
        "model": "configured-model",
        "prompt": "a cat running",
        "duration": 10,
        "prompt_extend": True,
        "watermark": False,
        "size": "1280*720",
    }]
    assert (result.video_url, result.duration, result.resolution, result.format) == (
        "https://example.test/clip.mp4", 10, "1280*720", "mp4",
    )


@pytest.mark.asyncio
async def test_responses_mode_client_generates_images_too(monkeypatch):
    calls = _fake_dashscope(
        monkeypatch,
        _ok(output={"choices": [{"message": {"content": [{"image": "https://example.test/out.png"}]}}]}),
    )
    client = create_model_client(
        ModelClientConfig(
            client_provider="DashScope",
            api_mode="responses",
            api_key="sk-test-key",
            api_base=_API_BASE,
            verify_ssl=False,
        ),
        ModelRequestConfig(model="configured-model"),
    )

    result = await client.generate_image([UserMessage(content="a red kite")])

    assert isinstance(client, ResponsesModelClient)
    assert [(call["sdk"], call["base_url"], call["api_key"], call["model"]) for call in calls] == [
        ("MultiModalConversation", _API_BASE, "sk-test-key", "configured-model"),
    ]
    assert result.images == ["https://example.test/out.png"]


_GENERATE_CALLS = [
    ("generate_image", "image generation"),
    ("generate_speech", "speech generation"),
    ("generate_video", "video generation"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("method", [method for method, _ in _GENERATE_CALLS])
async def test_other_profiles_refuse_media_generation(monkeypatch, method):
    calls = _fake_dashscope(monkeypatch, _ok())

    with pytest.raises(BaseError) as caught:
        await getattr(_client(endpoint_profile="openai"), method)([UserMessage(content="hello")])

    assert caught.value.status == StatusCode.MODEL_CALL_FAILED
    assert f"{method} is not supported by OpenAIModelClient for this endpoint_profile." in str(caught.value)
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "operation"), _GENERATE_CALLS)
async def test_refused_call_reports_dashscope_status_and_message(monkeypatch, method, operation):
    _fake_dashscope(monkeypatch, types.SimpleNamespace(status_code=400, code="InvalidParameter", message="bad size"))

    with pytest.raises(BaseError) as caught:
        await getattr(_client(), method)([UserMessage(content="hello")])

    assert caught.value.status == StatusCode.MODEL_CALL_FAILED
    assert (
        f"DashScope {operation} failed. HTTP status: 400, Error code: InvalidParameter, Error message: bad size"
    ) in str(caught.value)


@pytest.mark.asyncio
async def test_sdk_exception_becomes_model_call_failed(monkeypatch):
    _fake_dashscope(monkeypatch, error=ConnectionError("connection reset"))

    with pytest.raises(BaseError) as caught:
        await _client().generate_image([UserMessage(content="a red kite")])

    assert caught.value.status == StatusCode.MODEL_CALL_FAILED
    assert "Unexpected error during DashScope image generation: connection reset" in str(caught.value)
    assert isinstance(caught.value.__cause__, ConnectionError)
