# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""The API-key Responses client must build its address and headers like Chat mode."""

from __future__ import annotations

import httpx
import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.llm import Model, ModelClientConfig, ModelRequestConfig
from openjiuwen.core.foundation.llm.schema.config import LLMAuthMode
from openjiuwen.core.foundation.llm.utils.openai_urls import is_openai_api_host
from openjiuwen.core.foundation.llm.utils.responses_utils import OpenAIAccountResponsesError, build_headers

_RESPONSES_SSE = (
    "event: response.output_text.delta\n"
    'data: {"delta":"ok"}\n\n'
    "event: response.completed\n"
    'data: {"response":{"id":"resp-1","status":"completed",'
    '"usage":{"input_tokens":1,"output_tokens":1,"total_tokens":2}}}\n\n'
).encode()

_OPENROUTER_BASE = "https://openrouter.ai/api/v1"


def _responses_model(sent_requests: list[httpx.Request], api_base: str, **client_config) -> Model:
    """A Responses-mode Model built from ``api_base`` whose HTTP calls are answered locally and recorded.

    Only the network is replaced: the client still builds its own transport, so the address
    comes from the config as in real use.
    """

    async def handler(request: httpx.Request) -> httpx.Response:
        sent_requests.append(request)
        return httpx.Response(200, content=_RESPONSES_SSE, headers={"content-type": "text/event-stream"})

    client_config.setdefault("api_key", "sk-test")
    model = Model(
        ModelClientConfig(
            client_provider="OpenAI",
            api_base=api_base,
            api_mode="responses",
            verify_ssl=False,
            **client_config,
        ),
        ModelRequestConfig(model="gpt-5.6-luna"),
    )
    client = model._client
    build_transport = client._make_responses_transport

    def make_transport(*, timeout):
        transport = build_transport(timeout=timeout)
        transport._transport = httpx.MockTransport(handler)
        return transport

    client._make_responses_transport = make_transport
    return model


async def _call(model: Model, *, stream: bool, **kwargs) -> None:
    if stream:
        async for _ in model.stream("hello", **kwargs):
            pass
    else:
        await model.invoke("hello", **kwargs)


@pytest.mark.parametrize(
    ("api_base", "expected", "stream"),
    [
        (_OPENROUTER_BASE, f"{_OPENROUTER_BASE}/responses", False),
        # No ``/v1`` is invented for a base without one.
        ("https://api.deepseek.com", "https://api.deepseek.com/responses", False),
        (f"{_OPENROUTER_BASE}/", f"{_OPENROUTER_BASE}/responses", False),
        (f"{_OPENROUTER_BASE}/chat/completions", f"{_OPENROUTER_BASE}/responses", False),
        (f"{_OPENROUTER_BASE}/chat/completions", f"{_OPENROUTER_BASE}/responses", True),
        (f"{_OPENROUTER_BASE}/responses", f"{_OPENROUTER_BASE}/responses", False),
        (f"{_OPENROUTER_BASE}/responses", f"{_OPENROUTER_BASE}/responses", True),
        # Spaces and a newline around the base (for example from an env file) are trimmed first, as in Chat
        # mode, so a trailing /chat/completions is still found.
        (f"  {_OPENROUTER_BASE}/chat/completions\n", f"{_OPENROUTER_BASE}/responses", False),
    ],
)
@pytest.mark.asyncio
async def test_request_goes_to_one_responses_path(api_base, expected, stream):
    """A Chat-style base is cleaned up as in Chat mode, and ``/responses`` is never added twice."""
    sent_requests: list[httpx.Request] = []
    model = _responses_model(sent_requests, api_base)

    await _call(model, stream=stream)

    assert [str(request.url) for request in sent_requests] == [expected]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.asyncio
async def test_no_key_sends_no_authorization_header(stream):
    """``auth_mode="none"`` sends no ``Authorization`` header, as in Chat mode (not ``Bearer EMPTY``)."""
    sent_requests: list[httpx.Request] = []
    model = _responses_model(
        sent_requests,
        "http://localhost:11434/v1",
        api_key="",
        auth_mode=LLMAuthMode.NoneAuth,
        endpoint_profile="ollama",
    )

    await _call(model, stream=stream)

    assert len(sent_requests) == 1
    assert "authorization" not in sent_requests[0].headers


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.asyncio
async def test_custom_headers_without_key_send_only_the_custom_headers(stream):
    sent_requests: list[httpx.Request] = []
    model = _responses_model(
        sent_requests,
        "https://gateway.example/v1",
        api_key="",
        auth_mode=LLMAuthMode.CustomHeaders,
        custom_headers={"X-Api-Key": "gateway-key"},
    )

    await _call(model, stream=stream)

    assert "authorization" not in sent_requests[0].headers
    assert sent_requests[0].headers["X-Api-Key"] == "gateway-key"


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.asyncio
async def test_api_key_is_still_sent_as_bearer_token(stream):
    sent_requests: list[httpx.Request] = []
    model = _responses_model(sent_requests, _OPENROUTER_BASE, api_key="sk-test")

    await _call(model, stream=stream)

    assert sent_requests[0].headers["Authorization"] == "Bearer sk-test"


@pytest.mark.parametrize(
    ("api_base", "stream"),
    [
        ("https://api.openai.com/v1", False),
        # A regional host: an exact-host rule would refuse it.
        ("https://eu.api.openai.com/v1", True),
    ],
)
@pytest.mark.asyncio
async def test_session_headers_go_to_openai_api_hosts(api_base, stream):
    """OpenAI's own API hosts get the session headers (the full host list is in ``test_is_openai_api_host``)."""
    sent_requests: list[httpx.Request] = []
    model = _responses_model(sent_requests, api_base)

    await _call(model, stream=stream, session_id="session-1")

    assert sent_requests[0].headers["session_id"] == "session-1"
    assert sent_requests[0].headers["x-client-request-id"] == "session-1"


@pytest.mark.parametrize(
    ("api_base", "stream"),
    [
        (_OPENROUTER_BASE, False),
        # A look-alike host: a substring test would accept it.
        ("https://api.openai.com.evil.test/v1", True),
    ],
)
@pytest.mark.asyncio
async def test_session_headers_stay_off_other_hosts(api_base, stream):
    """Other hosts get no session headers (the full host list is in ``test_is_openai_api_host``)."""
    sent_requests: list[httpx.Request] = []
    model = _responses_model(sent_requests, api_base)

    await _call(model, stream=stream, session_id="session-1")

    assert len(sent_requests) == 1
    assert "session_id" not in sent_requests[0].headers
    assert "x-client-request-id" not in sent_requests[0].headers


@pytest.mark.parametrize(
    ("api_base", "expected"),
    [
        ("https://api.openai.com/v1", True),
        ("https://eu.api.openai.com/v1", True),
        ("https://API.OPENAI.COM:443/v1/chat/completions", True),
        (" https://us.api.openai.com/v1\n", True),
        # The host must be api.openai.com or a regional host under it, not a name that merely starts with it.
        ("https://api.openai.com.evil.test/v1", False),
        ("https://evilapi.openai.com/v1", False),
        ("https://openai.com/v1", False),
        ("https://chatgpt.com/backend-api/codex", False),
        (_OPENROUTER_BASE, False),
        ("https://dashscope.aliyuncs.com/compatible-mode/v1", False),
        ("https://api.deepseek.com", False),
        ("http://localhost:8000/v1", False),
        ("", False),
        (None, False),
    ],
)
def test_is_openai_api_host(api_base, expected):
    assert is_openai_api_host(api_base) is expected


def test_build_headers_without_token_has_no_authorization():
    headers = build_headers(access_token=None, session_id="session-1", extra_headers={"X-Test": "value"})

    assert "Authorization" not in headers
    assert headers["X-Test"] == "value"
    assert headers["session_id"] == "session-1"


def test_build_headers_still_rejects_an_empty_token():
    """``None`` means "no key needed"; an empty token is still a mistake."""
    with pytest.raises(OpenAIAccountResponsesError, match="requires an access token"):
        build_headers(access_token="")


@pytest.mark.parametrize(
    ("provider", "api_base", "advice"),
    [
        ("OpenAI", "https://open.bigmodel.cn/api/paas/v4", "Use 'https://open.bigmodel.cn/api/v1' as api_base"),
        (
            "Zhipu",
            "https://open.bigmodel.cn/api/paas/v4/chat/completions",
            "Use 'https://open.bigmodel.cn/api/v1' as api_base",
        ),
        ("OpenAI", "https://api.z.ai/api/paas/v4/", "Use 'https://api.z.ai/api/v1' as api_base"),
        (
            "OpenAI",
            "https://user:secret@api.z.ai/api/paas/v4?key=abc",
            "Use 'https://api.z.ai/api/v1' as api_base",
        ),
        # Coding plan accounts may be held to Chat Completions, so that advice comes first.
        (
            "OpenAI",
            "https://api.z.ai/api/coding/paas/v4",
            "Leave api_mode unset to use Chat Completions: coding plan accounts may not be able to use GLM's "
            "Responses API at 'https://api.z.ai/api/v1'.",
        ),
    ],
)
def test_glm_chat_base_is_refused_in_responses_mode(provider, api_base, advice):
    """GLM serves Responses under ``/api/v1``, not under its Chat base: say so when the model is built."""
    config = ModelClientConfig(client_provider=provider, api_key="sk-test", api_base=api_base, api_mode="responses")

    with pytest.raises(BaseError, match="GLM's Chat Completions address") as error:
        Model(config, ModelRequestConfig(model="glm-5.3"))

    message = str(error.value)
    assert advice in message
    assert "secret" not in message and "key=abc" not in message


@pytest.mark.parametrize(
    ("api_base", "api_mode"),
    [
        ("https://open.bigmodel.cn/api/v1", "responses"),
        ("https://api.z.ai/api/v1", "responses"),
        # Chat mode keeps using GLM's Chat base.
        ("https://open.bigmodel.cn/api/paas/v4", None),
    ],
)
def test_glm_responses_base_and_chat_mode_are_accepted(api_base, api_mode):
    Model(
        ModelClientConfig(client_provider="Zhipu", api_key="sk-test", api_base=api_base, api_mode=api_mode),
        ModelRequestConfig(model="glm-5.3"),
    )


def _answer_with(model: Model, handler) -> None:
    """Answer the model's Responses calls with ``handler`` instead of the recording one."""
    build_transport = model._client._make_responses_transport

    def make_transport(*, timeout):
        transport = build_transport(timeout=timeout)
        transport._transport = httpx.MockTransport(handler)
        return transport

    model._client._make_responses_transport = make_transport


@pytest.mark.parametrize(
    ("api_base", "shown_address"),
    [
        ("https://gateway.example/v1", "https://gateway.example/v1/responses"),
        # Credentials and the query string stay out of the message (and so out of the error log).
        # The query takes the /responses suffix with it, so only /v1 is left of the path.
        ("https://user:secret@gateway.example:8443/v1?key=abc", "https://gateway.example:8443/v1"),
    ],
    ids=["plain", "credentials"],
)
@pytest.mark.parametrize("status_code", [404, 405])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.asyncio
async def test_not_found_from_responses_adds_an_address_hint(api_base, shown_address, status_code, stream):
    """A 404 or 405 from ``/responses`` usually means the provider has no Responses API there."""
    model = _responses_model([], api_base)

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json={"error": {"message": "Not Found"}})

    _answer_with(model, handler)
    with pytest.raises(BaseError) as error:
        await _call(model, stream=stream)

    message = str(error.value)
    # The provider's text ends with a full stop before the hint starts.
    assert f"Error code: {status_code} - Not Found. A 404 or 405 can also mean" in message
    assert f"this address ({shown_address}) has no Responses API" in message
    assert "With an API key, leaving api_mode unset uses Chat Completions instead." in message
    assert "secret" not in message and "key=abc" not in message


@pytest.mark.asyncio
async def test_other_refusals_get_no_address_hint():
    model = _responses_model([], "https://gateway.example/v1")

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"message": "Bad input"}})

    _answer_with(model, handler)
    with pytest.raises(BaseError) as error:
        await _call(model, stream=False)

    assert "Error code: 400 - Bad input" in str(error.value)
    assert "has no Responses API" not in str(error.value)
