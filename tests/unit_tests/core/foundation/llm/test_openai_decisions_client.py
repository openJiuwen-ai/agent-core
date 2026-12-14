# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise the public native Decisions client through the OpenAI SDK transport."""

import asyncio
import json
from importlib import import_module

import httpx
import openai
import pytest

pytest.importorskip("openai.resources.decisions")
OpenAIDecisionsClient = import_module("openjiuwen.core.foundation.llm.decisions").OpenAIDecisionsClient


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [False, True])
async def test_multi_question_wire_and_answers(raw, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "host-key")
    monkeypatch.setenv("OPENAI_CUSTOM_HEADERS", "X-Host-Only: private\naUtHoRiZaTiOn: Bearer host-key")
    params = {
        "model": "fixture",
        "input": [{
            "role": "user",
            "content": [
                {"type": "input_json", "data": {"priority": 1}},
                {"type": "input_image", "image_url": "https://example.test/page.png"},
            ],
        }],
        "questions": [
            {"name": "ready", "type": "predicate", "instructions": "Ready?"},
            {"name": "pick", "type": "choice", "instructions": "Which?", "choices": [{"value": "a"}, {"value": "b"}]},
            {"name": "rank", "type": "score", "instructions": "Rank", "levels": [{"label": "low"}, {"label": "high"}]},
            {"name": "certain", "type": "predicate", "instructions": "Is it certain?"},
        ],
        "prompt_cache_key": "shared-observation",
        "prompt_cache_options": {"mode": "explicit", "ttl": "30m"},
        "safety_identifier": "fixture-user",
    }
    body = {
        "model": "fixture",
        "answers": [
            {"name": "ready", "type": "predicate", "probability": 0.875},
            {
                "name": "pick", "type": "choice", "choice": "a", "confidence": 1.0,
                "probabilities": [{"value": "a", "probability": 1.0}, {"value": "b", "probability": 0.0}],
            },
            {
                "name": "rank", "type": "score", "score": 1.0, "confidence": 1.0,
                "probabilities": [
                    {"label": "low", "value": 0, "probability": 0.0},
                    {"label": "high", "value": 1, "probability": 1.0},
                ],
            },
            {"name": "certain", "type": "refusal"},
        ],
        "usage": {"input_tokens": 24, "output_tokens": 3, "total_tokens": 27,
                  "input_tokens_details": {"cached_tokens": 16, "cache_write_tokens": 0},
                  "output_tokens_details": {"reasoning_tokens": 0}},
    }
    requests = []

    def send(request):
        requests.append(request)
        return httpx.Response(200, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as transport:
        async with OpenAIDecisionsClient(
            api_key=None if raw else "endpoint-key", api_base="https://example.test/proxy/v1", http_client=transport
        ) as client:
            if raw:
                assert await client.create_raw(**params) == body
            else:
                decision = await client.create(**params)
                assert decision.answers[0].probability == 0.875
                assert decision.answers[1].choice == "a"
                assert decision.answers[2].score == 1.0
                assert decision.answers[3].type == "refusal"
                assert decision.usage.input_tokens_details.cached_tokens == 16
        assert not transport.is_closed

    (request,) = requests
    assert request.method == "POST" and request.url.path == "/proxy/v1/decisions"
    assert json.loads(request.content) == params
    assert request.headers.get("authorization") == (None if raw else "Bearer endpoint-key")
    assert "x-host-only" not in request.headers


@pytest.mark.asyncio
async def test_error_and_cancellation_do_not_resend():
    attempts = []
    entered = asyncio.Event()

    async def send(request):
        attempts.append(request)
        if len(attempts) == 1:
            return httpx.Response(429, json={"error": {"code": "rate_limit_exceeded"}})
        entered.set()
        await asyncio.Event().wait()

    params = {"model": "fixture", "input": "text", "questions": [{"type": "predicate", "instructions": "Ready?"}]}
    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as transport:
        async with OpenAIDecisionsClient(api_key="test", http_client=transport) as client:
            with pytest.raises(openai.RateLimitError) as failure:
                await client.create(**params)
            assert failure.value.status_code == 429
            task = asyncio.create_task(client.create_raw(**params))
            await asyncio.wait_for(entered.wait(), timeout=2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    assert len(attempts) == 2


@pytest.mark.asyncio
async def test_closes_owned_transport_on_context_exit(monkeypatch):
    module = import_module("openjiuwen.core.foundation.llm.decisions")
    factory = module.create_encoding_aware_openai_client
    clients = []

    def record(**kwargs):
        sdk = factory(**kwargs)
        clients.append(sdk)
        return sdk

    monkeypatch.setattr(module, "create_encoding_aware_openai_client", record)
    with pytest.raises(LookupError):
        async with OpenAIDecisionsClient(api_key="test"):
            raise LookupError("caller failed")
    (sdk,) = clients
    assert sdk.is_closed()
