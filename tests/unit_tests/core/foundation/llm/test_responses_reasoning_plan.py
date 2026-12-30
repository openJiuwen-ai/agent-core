# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""The API-key Responses client must translate ``ReasoningConfig`` like the other clients."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.llm import Model, ModelClientConfig, ModelRequestConfig
from openjiuwen.core.foundation.llm.model_clients.openai_account_model_client import _ACCOUNT_REQUEST_DEFAULTS
from openjiuwen.core.foundation.llm.model_clients.responses_model_client import (
    ResponsesModelClient,
    ResponsesRequestDefaults,
)
from openjiuwen.core.foundation.llm.reasoning import REASONING_CONFIG_IGNORED
from openjiuwen.core.foundation.llm.schema.config import LLMApiMode, ReasoningConfig
from openjiuwen.core.foundation.llm.utils.responses_settings import AFFINITY_FIELDS
from openjiuwen.core.foundation.llm.utils.responses_transport import OpenAIAccountResponsesTransport

_RESPONSES_SSE = (
    "event: response.output_text.delta\n"
    'data: {"delta":"ok"}\n\n'
    "event: response.completed\n"
    'data: {"response":{"id":"resp-1","status":"completed",'
    '"usage":{"input_tokens":1,"output_tokens":1,"total_tokens":2}}}\n\n'
).encode()


_OPENAI_BASE = "https://api.openai.com/v1"
_OPENROUTER_BASE = "https://openrouter.ai/api/v1"
_DASHSCOPE_BASE = "https://dashscope.aliyuncs.com/compatible-mode/v1"


def _client_config(api_base: str = _OPENAI_BASE, **settings: Any) -> ModelClientConfig:
    # These cases check how reasoning settings are translated, so reasoning replay is off: what a
    # reasoning request asks for when it is on is tested in test_responses_reasoning_replay.py.
    extensions = {"responses": {"reasoning_replay": "off"}, **settings.pop("extensions", {})}
    return ModelClientConfig(
        client_provider="OpenAI",
        api_key="sk-test",
        api_base=api_base,
        api_mode="responses",
        verify_ssl=False,
        extensions=extensions,
        **settings,
    )


def _build(client: ResponsesModelClient, **call_kwargs: Any) -> dict[str, Any]:
    return client._build_responses_request_body(
        messages="hello",
        tools=None,
        temperature=None,
        top_p=None,
        model=None,
        max_tokens=None,
        stop=None,
        **call_kwargs,
    )


def _body(
    configured: Any = None, *, model: str = "gpt-5.6-luna", api_base: str = _OPENAI_BASE, **call_kwargs: Any
) -> dict[str, Any]:
    config = ModelRequestConfig(model=model, reasoning=configured)
    return _build(ResponsesModelClient(config, _client_config(api_base)), **call_kwargs)


@pytest.mark.parametrize(
    "configured, expected",
    [
        (ReasoningConfig(effort="high"), {"effort": "high"}),
        (ReasoningConfig(mode="enabled", effort="low"), {"effort": "low"}),
        ({"mode": "auto", "effort": "medium"}, {"effort": "medium"}),
        ({"effort": "none"}, {"effort": "none"}),
    ],
)
def test_configured_reasoning_is_sent_as_responses_reasoning(configured, expected):
    body = _body(configured)

    assert body["reasoning"] == expected


@pytest.mark.parametrize(
    "configured",
    [
        ReasoningConfig(mode="enabled"),
        ReasoningConfig(mode="enabled", budget_tokens=2000),
        ReasoningConfig(),
    ],
)
def test_configured_reasoning_without_a_responses_effort_is_omitted(configured):
    """``mode`` and ``budget_tokens`` have no Responses field."""
    body = _body(configured)

    assert "reasoning" not in body
    assert "mode" not in body
    assert "budget_tokens" not in body


def test_call_reasoning_config_overrides_configured_reasoning():
    body = _body(ReasoningConfig(effort="high"), reasoning=ReasoningConfig(effort="low"))

    assert body["reasoning"] == {"effort": "low"}


def test_call_reasoning_dict_with_new_keys_is_translated():
    body = _body(reasoning={"mode": "enabled", "effort": "minimal"})

    assert body["reasoning"] == {"effort": "minimal"}


def test_call_reasoning_none_clears_configured_reasoning():
    body = _body(ReasoningConfig(effort="high"), reasoning=None)

    assert "reasoning" not in body


@pytest.mark.parametrize("where", ["config", "call"])
def test_raw_responses_reasoning_dict_is_sent_unchanged(where):
    """Dicts that already use Responses fields (e.g. ``summary``) are passed through as before."""
    raw = {"effort": "high", "summary": "auto"}
    body = _body(raw) if where == "config" else _body(reasoning=raw)

    assert body["reasoning"] == raw


_OFF = {"effort": "none"}


@pytest.mark.parametrize(
    "setting, sent, warned",
    [
        ({"reasoning_effort": "high"}, {"reasoning": {"effort": "high"}}, None),
        ({"reasoning_effort": "off"}, {"reasoning": _OFF}, None),
        ({"thinking": {"type": "disabled"}}, {"reasoning": _OFF}, None),
        ({"thinking": {"type": "enabled", "budget_tokens": 2048}}, {}, "thinking.budget_tokens"),
        ({"enable_thinking": False}, {"reasoning": _OFF}, None),
        ({"enable_thinking": True}, {}, None),
        (
            {"chat_template_kwargs": {"enable_thinking": False, "k": 1}},
            {"reasoning": _OFF, "chat_template_kwargs": {"k": 1}},
            None,
        ),
        ({"enable_thinking": 0}, {}, "enable_thinking"),
        ({"thinking_budget": 1024}, {}, "thinking_budget"),
        ({"thinking_strategy": "auto"}, {}, "thinking_strategy"),
        ({"n": 2}, {}, "n"),
        ({"max_completion_tokens": 64}, {"max_output_tokens": 64}, None),
        *[({field: "x"}, {}, None) for field in (*AFFINITY_FIELDS, "route_hint")],
    ],
)
@pytest.mark.parametrize("where", ["call keyword", "call extra_body", "config", "config extra_body"])
def test_chat_only_setting_is_translated_wherever_it_is_set(setting, sent, warned, where):
    """A Chat-only setting becomes its Responses form, or is left out, wherever the caller puts it.

    ``route_hint`` is this client's configured KV-cache affinity field. A warning is logged once per client.
    """
    config = {"config": setting, "config extra_body": {"extra_body": setting}}.get(where, {})
    client = ResponsesModelClient(
        ModelRequestConfig(model="gpt-5.6-luna", **config),
        _client_config(extensions={"kv_cache": {"affinity_field": "route_hint"}}),
    )
    call = {"call keyword": setting, "call extra_body": {"extra_body": setting}}.get(where, {})
    logger = MagicMock()

    with patch.object(client, "_logger", return_value=logger):
        bodies = [_build(client, **call), _build(client, **call)]

    for body in bodies:
        assert {key: body[key] for key in sent} == sent
        assert ("reasoning" in body) == ("reasoning" in sent)
        assert not (setting.keys() - sent.keys()) & body.keys()
    not_sent = [logged.args[1] for logged in logger.warning.call_args_list if len(logged.args) > 1]
    assert not_sent == ([warned] if warned else [])


_RAW_REASONING = {"effort": "high", "summary": "auto"}


@pytest.mark.parametrize(
    "configured, call, sent, overridden",
    [
        (None, {"reasoning": _RAW_REASONING, "thinking": {"type": "disabled"}}, _RAW_REASONING, False),
        (ReasoningConfig(effort="high"), {"thinking": {"type": "disabled"}}, _OFF, True),
        (ReasoningConfig(effort="high"), {"thinking": {"type": "enabled"}}, None, True),
        (_RAW_REASONING, {"thinking": {"type": "disabled"}}, _OFF, True),
    ],
    ids=[
        "raw_dict_beats_switch",
        "switch_beats_reasoning_config",
        "enabled_switch_means_provider_default",
        "call_switch_beats_configured_raw_dict",
    ],
)
def test_reasoning_precedence_between_raw_dict_switch_and_config(configured, call, sent, overridden):
    """A raw ``reasoning`` dict on the call beats the call's old switches. A switch on the call beats the
    model config's reasoning setting, a raw dict included, with today's warning; the dict's ``summary`` is not kept.
    """
    logger = MagicMock()

    with patch("openjiuwen.core.foundation.llm.reasoning.logger", logger):
        body = _body(configured, **call)

    assert body.get("reasoning") == sent
    assert "thinking" not in body
    logged = [warning.args for warning in logger.warning.call_args_list]
    assert logged == ([("Reasoning config resolution: %s", REASONING_CONFIG_IGNORED)] if overridden else [])


def test_chatgpt_login_default_yields_to_an_off_switch():
    """The ChatGPT-login default (medium effort) applies only when nothing asks for a reasoning setting."""
    client = ResponsesModelClient(ModelRequestConfig(model="gpt-5.6-luna"), _client_config())
    client._request_defaults = lambda: _ACCOUNT_REQUEST_DEFAULTS

    assert _build(client, reasoning_effort="none")["reasoning"] == _OFF
    assert _build(client)["reasoning"] == {"effort": "medium", "summary": "auto"}


@pytest.mark.parametrize(
    "model, setting, sent",
    [
        ("gpt-6-astra", {"thinking": {"type": "disabled"}}, None),
        ("gpt-6-astra", {"enable_thinking": False}, None),
        ("gpt-6-astra", {"reasoning_effort": "none"}, None),
        ("gpt-5.6-luna", {"enable_thinking": False}, _OFF),
        ("gpt-6-astra", {"enable_thinking": True}, {"effort": "medium", "summary": "auto"}),
    ],
    ids=["thinking_disabled", "enable_thinking_false", "effort_none", "model_that_can_stop", "on_switch"],
)
@pytest.mark.parametrize("where", ["call keyword", "call extra_body", "config"])
def test_thinking_off_switch_keeps_the_chatgpt_login_default_out(model, setting, sent, where):
    """Thinking off on a model that never stops sends no reasoning: the plan's ``reasoning=None`` keeps the
    ChatGPT-login default out. A model that can stop gets ``effort: "none"``; an on switch keeps the default.
    """
    config = setting if where == "config" else {}
    client = ResponsesModelClient(ModelRequestConfig(model=model, **config), _client_config())
    client._request_defaults = lambda: _ACCOUNT_REQUEST_DEFAULTS
    call = {"call keyword": setting, "call extra_body": {"extra_body": setting}}.get(where, {})

    body = _build(client, **call)

    assert body.get("reasoning") == sent
    assert not setting.keys() & body.keys()


@pytest.mark.parametrize(
    "configured, call, sent",
    [
        ({"enable_thinking": False}, {"reasoning_effort": "high"}, {"effort": "high"}),
        ({"thinking": {"type": "disabled"}}, {"enable_thinking": True}, None),
        ({"enable_thinking": False}, {"enable_thinking": 1}, _OFF),
    ],
    ids=["call_effort_beats_config_off", "call_on_beats_config_off", "unread_call_value_leaves_config_off"],
)
@pytest.mark.parametrize("call_place", ["keyword", "extra_body"])
def test_call_switches_replace_the_config_switches(configured, call, sent, call_place):
    """The call's thinking switches replace the model config's as a group; a value not understood takes no part."""
    client = ResponsesModelClient(ModelRequestConfig(model="gpt-5.6-luna", **configured), _client_config())

    body = _build(client, **(call if call_place == "keyword" else {"extra_body": call}))

    assert body.get("reasoning") == sent
    assert not (configured.keys() | call.keys()) & body.keys()


@pytest.mark.parametrize("login", [False, True], ids=["api_key", "chatgpt_login"])
def test_max_completion_tokens_warning_only_when_an_output_limit_is_sent(login):
    """``max_tokens`` beats ``max_completion_tokens``; the warning says so only when the client sends a limit."""
    client = ResponsesModelClient(
        ModelRequestConfig(model="gpt-5.6-luna", max_tokens=100, max_completion_tokens=50), _client_config()
    )
    if login:
        client._request_defaults = lambda: _ACCOUNT_REQUEST_DEFAULTS
    logger = MagicMock()

    with patch.object(client, "_logger", return_value=logger):
        body = _build(client)

    assert body.get("max_output_tokens") == (None if login else 100)
    assert "max_completion_tokens" not in body
    warned = [logged.args[1:] for logged in logger.warning.call_args_list]
    assert warned == ([] if login else [(50, 100)])


@pytest.mark.parametrize(
    "api_base, model, sent",
    [
        ("https://api.deepseek.com/v1", "deepseek-v4-flash", _OFF),
        (_DASHSCOPE_BASE, "qwen3.8-flash", _OFF),
        (_OPENAI_BASE, "gpt-5.5", _OFF),
        (_OPENAI_BASE, "gpt-5-mini", None),
        (_OPENAI_BASE, "gpt-6-astra", None),
        # GLM's Responses base: its Chat base /api/paas/v4 is refused in Responses mode.
        ("https://open.bigmodel.cn/api/v1", "glm-5.3", None),
        (_DASHSCOPE_BASE, "glm-5.3", None),
        (_OPENROUTER_BASE, "z-ai/glm-5.3", None),
        ("https://api.moonshot.cn/v1", "kimi-k3", None),
        (_OPENROUTER_BASE, "moonshotai/kimi-k3", _OFF),
        ("https://api.minimax.io/v1", "minimax-m3.1-flash", None),
        (_OPENROUTER_BASE, "minimax/minimax-m3.1-flash", None),
    ],
)
@pytest.mark.parametrize(
    "off",
    [ReasoningConfig(mode="disabled"), ReasoningConfig(mode="disabled", effort="high"), ReasoningConfig(effort="off")],
    ids=["disabled", "disabled_with_effort", "effort_off"],
)
def test_thinking_off_sends_effort_none_unless_the_model_never_stops(api_base, model, sent, off):
    """Thinking off is ``effort: "none"``; a model the capability table lists without "off" gets no reasoning."""
    body = _body(off, model=model, api_base=api_base)

    assert body.get("reasoning") == sent


def test_other_request_extras_are_still_forwarded():
    config = ModelRequestConfig(
        model="gpt-5.6-luna",
        reasoning=ReasoningConfig(effort="high"),
        prompt_cache_key="cache-1",
    )
    client = ResponsesModelClient(config, _client_config())
    body = client._build_responses_request_body(
        messages="hello",
        tools=None,
        temperature=None,
        top_p=None,
        model=None,
        max_tokens=None,
        stop=None,
        extra_body={"text": {"verbosity": "low"}},
    )

    assert body["reasoning"] == {"effort": "high"}
    assert body["prompt_cache_key"] == "cache-1"
    assert body["text"] == {"verbosity": "low"}


@pytest.mark.parametrize(
    "provider, api_base",
    [
        ("OpenAI", "https://api.openai.com/v1"),
        ("DeepSeek", "https://api.deepseek.com/v1"),
        ("DashScope", "https://dashscope.aliyuncs.com/compatible-mode/v1"),
    ],
)
def test_client_without_api_mode_uses_the_responses_rules_on_a_config_copy(provider, api_base):
    """Without ``api_mode`` the Chat rules used to apply: no effort for OpenAI, Chat-only fields for the others."""
    client_config = ModelClientConfig(client_provider=provider, api_key="sk-test", api_base=api_base, verify_ssl=False)
    client = ResponsesModelClient(
        ModelRequestConfig(model="gpt-5.6-luna", reasoning=ReasoningConfig(effort="high")), client_config
    )

    body = client._build_responses_request_body(
        messages="hello", tools=None, temperature=None, top_p=None, model=None, max_tokens=None, stop=None
    )

    assert body["reasoning"]["effort"] == "high"
    assert not {"thinking", "enable_thinking", "thinking_budget"} & body.keys()
    assert client.model_client_config.api_mode == LLMApiMode.Responses
    assert client_config.api_mode is None


@pytest.mark.parametrize("api_mode", ["chat_completions", "anthropic_messages"])
def test_client_refuses_another_api_mode(api_mode):
    client_config = ModelClientConfig(
        client_provider="OpenAI", api_key="sk-test", api_base="https://api.openai.com/v1", api_mode=api_mode
    )

    with pytest.raises(BaseError, match="needs api_mode='responses'"):
        ResponsesModelClient(ModelRequestConfig(model="gpt-5.6-luna"), client_config)


def test_reasoning_default_cannot_be_changed_in_place():
    """One defaults object serves every client of a class, such as every ChatGPT-login client."""
    source = {"effort": "medium"}
    defaults = ResponsesRequestDefaults(reasoning=source)
    source["effort"] = "high"

    assert defaults.reasoning == {"effort": "medium"}
    with pytest.raises(TypeError):
        defaults.reasoning["effort"] = "high"
    with pytest.raises(TypeError):
        _ACCOUNT_REQUEST_DEFAULTS.reasoning["effort"] = "high"


def _responses_model(sent_bodies: list[dict], reasoning: Any) -> Model:
    """A Responses-mode Model whose HTTP calls are answered locally and recorded."""

    async def handler(request: httpx.Request) -> httpx.Response:
        sent_bodies.append(json.loads(request.content.decode()))
        return httpx.Response(200, content=_RESPONSES_SSE, headers={"content-type": "text/event-stream"})

    model = Model(_client_config(), ModelRequestConfig(model="gpt-5.6-luna", reasoning=reasoning))
    client = model._client
    client._make_responses_transport = lambda **_: OpenAIAccountResponsesTransport(
        transport=httpx.MockTransport(handler),
        request_fallback=client._responses_request_fallback,
    )
    return model


@pytest.mark.asyncio
async def test_invoke_sends_translated_reasoning():
    sent_bodies: list[dict] = []
    model = _responses_model(sent_bodies, ReasoningConfig(mode="enabled", effort="high"))

    response = await model.invoke("hello")

    assert response.content == "ok"
    assert len(sent_bodies) == 1
    assert sent_bodies[0]["reasoning"] == {"effort": "high"}


@pytest.mark.asyncio
async def test_stream_sends_translated_reasoning():
    sent_bodies: list[dict] = []
    model = _responses_model(sent_bodies, ReasoningConfig(mode="disabled"))

    chunks = [chunk async for chunk in model.stream("hello")]

    assert "".join(chunk.content or "" for chunk in chunks) == "ok"
    assert len(sent_bodies) == 1
    assert sent_bodies[0]["reasoning"] == {"effort": "none"}
