# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Every LLM request carries the running agent's session id in ``x-session-id``."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from openjiuwen.core.foundation.llm import Model, ModelClientConfig, ModelRequestConfig
from openjiuwen.core.runner import Runner
from openjiuwen.core.session import with_session
from openjiuwen.core.session.agent import create_agent_session
from openjiuwen.core.session.agent_team import create_agent_team_session
from openjiuwen.core.single_agent import AgentCard
from openjiuwen.core.single_agent.agents.react_agent import ReActAgent, ReActAgentConfig
from tests.unit_tests.fixtures.fake_llm_servers import fake_model_server  # noqa: F401  (fixture)

_HEADER = "x-session-id"


def _model(**client_kwargs: Any) -> Model:
    values = {
        "client_provider": "OpenAI",
        "api_key": "mock-api-key",
        "api_base": "https://api.example.test/v1",
        "verify_ssl": False,
        **client_kwargs,
    }
    return Model(ModelClientConfig(**values), ModelRequestConfig(model="gpt-test"))


@with_session()
async def _call(llm: Model, *, session: Any = None, stream: bool = False, **kwargs: Any) -> None:
    if not stream:
        await llm.invoke("hi", **kwargs)
        return
    async for _ in llm.stream("hi", **kwargs):
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("api_mode", [None, "responses"])
async def test_header_is_sent_by_default(fake_model_server, api_mode, stream):  # noqa: F811
    await _call(_model(api_mode=api_mode), session=create_agent_session(session_id="s1"), stream=stream)

    assert fake_model_server.requests[0].headers[_HEADER] == "s1"


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_anthropic_requests_carry_the_header(monkeypatch, stream):
    model = _model(client_provider="Anthropic")
    sent: list[dict[str, Any]] = []

    class _Stop(Exception):
        pass

    class _Messages:
        def __getattr__(self, name: str) -> Any:
            def send(**params: Any) -> None:
                sent.append(params)
                raise _Stop()

            return send

    class _Client:
        messages = _Messages()

        async def close(self) -> None:
            return None

    monkeypatch.setattr(model._client, "_create_async_anthropic_client", lambda *_, **__: _Client())

    with pytest.raises(Exception):
        await _call(model, session=create_agent_session(session_id="s1"), stream=stream)

    assert sent[0]["extra_headers"][_HEADER] == "s1"


@pytest.mark.asyncio
async def test_no_session_sends_no_header_unless_a_fallback_is_set(fake_model_server):  # noqa: F811
    await _call(_model())
    await _call(_model(session_header={"fallback": "unscoped"}))

    plain, with_fallback = fake_model_server.requests
    assert _HEADER not in plain.headers
    assert with_fallback.headers[_HEADER] == "unscoped"


@pytest.mark.asyncio
async def test_header_can_be_renamed_prefixed_or_turned_off(fake_model_server):  # noqa: F811
    session = create_agent_session(session_id="s1")
    await _call(_model(session_header={"name": "X-Agent-Session", "prefix": "jiuwen:"}), session=session)
    await _call(_model(session_header=None), session=session)

    renamed, disabled = fake_model_server.requests
    assert renamed.headers["x-agent-session"] == "jiuwen:s1"
    assert _HEADER not in renamed.headers
    assert _HEADER not in disabled.headers


@pytest.mark.asyncio
async def test_header_precedence(fake_model_server):  # noqa: F811
    """Request header, then the real session, then the model's configured header, then the fallback."""
    model = _model(custom_headers={"X-Session-Id": "configured"}, session_header={"fallback": "unscoped"})
    session = create_agent_session(session_id="s1")
    await _call(model, session=session, custom_headers={"X-SESSION-ID": "request"})
    await _call(model, session=session)
    await _call(model)

    assert [request.headers[_HEADER] for request in fake_model_server.requests] == ["request", "s1", "configured"]


@pytest.mark.asyncio
async def test_concurrent_agents_sharing_a_model_keep_their_own_id(fake_model_server):  # noqa: F811
    model = _model()
    team = create_agent_team_session(session_id="s1", team_id="t1")
    member = team.create_agent_session(card=AgentCard(id="m1", name="m1"), member_name="m1")
    subagent = create_agent_session(session_id="s1_sub_explore", parent_session_id="s1")
    main = create_agent_session(session_id="s1")

    await asyncio.gather(*(
        _call(model, session=session, custom_headers={"X-Expected": expected})
        for session, expected in (
            (main, "s1"),
            (member, "team:s1:team:t1:member:m1"),
            (subagent, "s1_sub_explore"),
        )
    ))

    assert len(fake_model_server.requests) == 3
    for request in fake_model_server.requests:
        assert request.headers[_HEADER] == request.headers["x-expected"]


@pytest.mark.asyncio
async def test_unsafe_session_id_is_sent_as_a_stable_hash(fake_model_server):  # noqa: F811
    for _ in range(2):
        await _call(_model(), session=create_agent_session(session_id="会话-1"))

    first, second = (request.headers[_HEADER] for request in fake_model_server.requests)
    assert first == second
    assert first.startswith("sha256-")


@pytest.mark.asyncio
async def test_kv_cache_management_uses_the_id_it_was_given(fake_model_server):  # noqa: F811
    model = _model(extensions={"kv_cache": {"mode": "affinity"}})

    @with_session()
    async def evict(session: Any = None) -> None:
        await model.evict_kvc(session_id="s1:compressor:dialogue", parent_session_id="s1")

    await evict(create_agent_session(session_id="s1"))

    request = fake_model_server.requests[0]
    assert request.headers[_HEADER] == "s1:compressor:dialogue"
    assert request.body["agent_hint"]["session_id"] == "s1:compressor:dialogue"


@pytest.mark.asyncio
async def test_affinity_stream_header_matches_the_body_id(monkeypatch):
    sent: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        chunk = '{"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}'
        return httpx.Response(200, text=f"data: {chunk}\n\ndata: [DONE]\n\n")

    class _FakeHttpClient(httpx.AsyncClient):
        def __init__(self, **_: Any) -> None:
            super().__init__(transport=httpx.MockTransport(handle))

    monkeypatch.setattr(
        "openjiuwen.core.foundation.llm.model_clients.openai_model_client.httpx.AsyncClient",
        _FakeHttpClient,
    )
    model = _model(extensions={"kv_cache": {"mode": "affinity"}})

    await _call(model, session=create_agent_session(session_id="s1"), stream=True, session_id="child")

    assert sent[0].headers[_HEADER] == "child"
    assert sent[0].headers["authorization"] == "Bearer mock-api-key"


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["openai", "anthropic"])
@pytest.mark.parametrize("stream", [False, True])
async def test_shared_router_adds_the_header_per_request(monkeypatch, provider, stream):
    pytest.importorskip("intelli_router")
    sent: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(400, json={"error": {"message": "stop here"}})

    model = _model(
        client_provider="intelli_router",
        intelli_router_deployments=[{
            "id": "d1",
            "model_name": "m",
            "api_key": "mock-api-key",
            "api_base": "https://router.example.test",
            "provider": provider,
        }],
        intelli_router_num_retries=0,
    )
    router = model._client._router
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http_client:
        monkeypatch.setattr(router, "_ensure_client", lambda *_: http_client)
        monkeypatch.setattr(model._client, "_router_config", None)
        for session_id in ("s1", "s2"):
            with pytest.raises(Exception):
                await _call(model, session=create_agent_session(session_id=session_id), stream=stream, model="m")

    assert {request.headers[_HEADER] for request in sent} == {"s1", "s2"}


def test_routers_with_different_header_settings_are_not_shared():
    pytest.importorskip("intelli_router")
    deployment = {"id": "d1", "model_name": "m", "api_key": "k", "api_base": "https://router.example.test"}
    common = {"client_provider": "intelli_router", "intelli_router_deployments": [deployment]}

    enabled = _model(**common)
    disabled = _model(**common, session_header=None)

    assert enabled._client._router is not disabled._client._router


@pytest.mark.parametrize(
    "settings",
    [{"name": "Authorization"}, {"name": "bad name"}, {"name": ""}, {"prefix": "a\r\nb"}],
)
def test_invalid_settings_are_rejected(settings):
    with pytest.raises(ValidationError):
        ModelClientConfig(
            client_provider="OpenAI", api_key="k", api_base="https://api.example.test", session_header=settings,
        )


@pytest.mark.asyncio
async def test_agent_run_sends_its_session_id(fake_model_server):  # noqa: F811
    agent = ReActAgent(card=AgentCard(id="main", name="main"))
    config = ReActAgentConfig()
    config.configure_prompt_template([{"role": "system", "content": "Answer."}])
    agent.configure(config)
    agent.set_llm(_model())

    await Runner.start()
    try:
        await agent.invoke({"query": "hi", "conversation_id": "s1"}, session=create_agent_session(session_id="s1"))
    finally:
        await Runner.stop()

    assert fake_model_server.requests
    assert {request.headers[_HEADER] for request in fake_model_server.requests} == {"s1"}
