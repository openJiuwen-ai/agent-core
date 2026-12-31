# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""The Responses rules table, the ``extensions.responses`` options block and the request plan."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from openjiuwen.core.foundation.llm import AssistantMessage, ModelClientConfig, ModelRequestConfig, UserMessage
from openjiuwen.core.foundation.llm.model_clients.responses_model_client import ResponsesModelClient
from openjiuwen.core.foundation.llm.schema.config import ResponsesExtensionConfig
from openjiuwen.core.foundation.llm.utils import responses_utils
from openjiuwen.core.foundation.llm.utils.endpoint_profiles import (
    normalize_model_client_config,
    resolve_responses_rules,
)
from openjiuwen.core.foundation.llm.utils.responses_items import saved_reply_items
from openjiuwen.core.foundation.llm.utils.responses_plan import resolve_request_plan
from openjiuwen.core.foundation.llm.utils.responses_tool_layout import tool_layout_note


def _config(
    client_provider: str = "OpenAI", api_base: str = "https://api.openai.com/v1", **fields: Any
) -> ModelClientConfig:
    return ModelClientConfig(
        client_provider=client_provider,
        api_key="sk-test",
        api_base=api_base,
        api_mode="responses",
        **fields,
    )


@pytest.mark.parametrize(
    "fields, expected",
    [
        ({}, "openai"),
        ({"api_base": "http://localhost:8000/v1"}, "default"),
        ({"api_base": "https://api.openai.com.evil.test/v1"}, "default"),
        ({"api_base": "https://openrouter.ai/api/v1"}, "openrouter"),
        ({"client_provider": "DeepSeek", "api_base": "https://api.deepseek.com"}, "deepseek"),
        ({"endpoint_profile": "vllm", "api_base": "http://localhost:8000/v1"}, "vllm"),
        ({"client_provider": "SiliconFlow", "api_base": "https://api.siliconflow.cn/v1"}, "default"),
        ({"client_provider": "OpenAIAccount", "api_base": "https://chatgpt.com/backend-api/codex"}, "chatgpt"),
        ({"auth_mode": "openai_account_oauth"}, "chatgpt"),
    ],
)
def test_each_config_gets_its_row_of_the_rules_table(fields, expected):
    """One case for each way a row is picked, with the same row after normalizing, as the client factory does.

    The ways: OpenAI's own host or another (a look-alike included), the provider named by the host, a
    provider alias, an endpoint profile, a provider without a row of its own, and the ChatGPT login by
    provider or by auth mode.
    """
    config = _config(**fields)

    assert resolve_responses_rules(config).name == expected
    assert resolve_responses_rules(normalize_model_client_config(config)).name == expected


def test_the_options_block_refuses_a_key_it_does_not_know():
    """Unlike the rest of ``extensions``, a misspelt Responses switch fails when the config is built."""
    with pytest.raises(ValidationError, match="unknown_switch"):
        _config(extensions={"responses": {"unknown_switch": True}})

    # Normalizing rebuilds the config from its dump, and the empty block survives that.
    config = normalize_model_client_config(_config(client_provider="DeepSeek", extensions={"responses": {}}))
    assert config.extensions.responses == ResponsesExtensionConfig()


def test_an_empty_options_block_in_yaml_sets_no_switch():
    """YAML reads ``responses:`` with nothing under it as ``None``; the config builds as with ``{}``."""
    assert _config(extensions={"responses": None}).extensions.responses == ResponsesExtensionConfig()


@pytest.mark.parametrize(("line", "value"), [
    pytest.param("reasoning_replay: off", "off", id="bare_off"),
    pytest.param("reasoning_replay: on", "auto", id="bare_on"),
    pytest.param('reasoning_replay: "off"', "off", id="quoted_off"),
    pytest.param("announce_tools: off", "off", id="announce_tools_bare_off"),
])
def test_yaml_s_bare_on_and_off_set_the_switches(line, value):
    """YAML reads an unquoted ``on`` or ``off`` as a boolean, which a switch takes as ``"auto"`` or ``"off"``."""
    responses = yaml.safe_load(f"responses:\n  {line}\n")["responses"]
    switch = line.split(":")[0]

    assert getattr(_config(extensions={"responses": responses}).extensions.responses, switch) == value


def test_each_request_passes_its_plan_to_convert_messages(monkeypatch):
    plans = []
    convert_messages = responses_utils.convert_messages

    def spy(messages, *, plan=None, **kwargs):
        plans.append(plan)
        return convert_messages(messages, plan=plan, **kwargs)

    monkeypatch.setattr(responses_utils, "convert_messages", spy)
    client = ResponsesModelClient(ModelRequestConfig(model="gpt-5.6-luna"), _config())
    for model in (None, "gpt-5.6-mini"):
        client._build_responses_request_body(
            messages="hello", tools=None, model=model, temperature=None, top_p=None, max_tokens=None, stop=None
        )

    assert [(plan.model, plan.rules.name) for plan in plans] == [("gpt-5.6-luna", "openai"), ("gpt-5.6-mini", "openai")]
    assert plans[0].options == client.model_client_config.extensions.responses
    assert plans[0].options is not client.model_client_config.extensions.responses


_LOOKUP = {"type": "function", "name": "lookup_code", "description": "Stock code.", "parameters": {"type": "object"}}
_PRICE = {"type": "function", "name": "get_price", "description": "Latest price.", "parameters": {"type": "object"}}


def _second_request(plan, *, sent_with=None) -> dict:
    """Round 2, which adds ``get_price``, after a reply that noted how round 1 sent only ``lookup_code``."""
    first = responses_utils.build_request_body(model=plan.model, messages="Go.", tools=[_LOOKUP], plan=plan)
    saved = {**saved_reply_items([], origin=plan.origin, reasoning_tokens=0), "tool_layout": tool_layout_note(first)}
    history = [UserMessage(content="Go."), AssistantMessage(content="Done.", metadata={"responses_items": saved})]
    return responses_utils.build_request_body(
        model=plan.model, messages=history, tools=[_LOOKUP, _PRICE], plan=sent_with or plan
    )


@pytest.mark.parametrize(("fields", "announces"), [
    pytest.param({}, True, id="openai"),
    pytest.param({"client_provider": "OpenAIAccount", "api_base": "https://chatgpt.com/backend-api/codex"}, True,
                 id="chatgpt_login"),
    pytest.param({"client_provider": "Moonshot", "api_base": "https://api.moonshot.ai/v1"}, True, id="kimi"),
    # DeepSeek drops an item it doesn't know without a word, so the tool would be lost.
    pytest.param({"client_provider": "DeepSeek", "api_base": "https://api.deepseek.com"}, False, id="deepseek"),
    pytest.param({"endpoint_profile": "vllm", "api_base": "http://localhost:8000/v1"}, False, id="vllm"),
    pytest.param({"api_base": "https://openrouter.ai/api/v1"}, False, id="openrouter"),
    pytest.param({"api_base": "http://localhost:8000/v1"}, False, id="default_row"),
    pytest.param({"extensions": {"responses": {"announce_tools": "off"}}}, False, id="openai_turned_off"),
])
def test_request_body_announces_only_where_the_rules_allow(fields, announces):
    """Round 2 adds a tool to a reply that noted round 1's layout: an item where the rules allow, else today's list."""
    second = _second_request(resolve_request_plan(_config(**fields), model="gpt-5.6-luna"))

    if announces:
        assert second["tools"] == [_LOOKUP]
        assert second["input"][-1] == {"type": "additional_tools", "role": "developer", "tools": [_PRICE]}
    else:
        assert second["tools"] == [_LOOKUP, _PRICE]
        assert all(item.get("type") != "additional_tools" for item in second["input"])


def test_a_plan_without_an_origin_announces_nothing():
    """A plan built without an origin matches no saved reply (as for reasoning), so it sends today's list."""
    plan = resolve_request_plan(_config(), model="gpt-5.6-luna")

    second = _second_request(plan, sent_with=dataclasses.replace(plan, origin=None))

    assert second["tools"] == [_LOOKUP, _PRICE]
    assert all(item.get("type") != "additional_tools" for item in second["input"])
