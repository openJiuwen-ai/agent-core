# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""The Responses rules table, the ``extensions.responses`` options block and the request plan."""

from __future__ import annotations

from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from openjiuwen.core.foundation.llm import ModelClientConfig, ModelRequestConfig
from openjiuwen.core.foundation.llm.model_clients.responses_model_client import ResponsesModelClient
from openjiuwen.core.foundation.llm.schema.config import ResponsesExtensionConfig
from openjiuwen.core.foundation.llm.utils import responses_utils
from openjiuwen.core.foundation.llm.utils.endpoint_profiles import (
    normalize_model_client_config,
    resolve_responses_rules,
)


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
])
def test_yaml_s_bare_on_and_off_set_the_replay_switch(line, value):
    """YAML reads an unquoted ``on`` or ``off`` as a boolean, which the switch takes as ``"auto"`` or ``"off"``."""
    responses = yaml.safe_load(f"responses:\n  {line}\n")["responses"]

    assert _config(extensions={"responses": responses}).extensions.responses.reasoning_replay == value


def test_each_request_passes_its_plan_to_convert_messages(monkeypatch):
    plans = []
    convert_messages = responses_utils.convert_messages

    def spy(messages, *, plan=None):
        plans.append(plan)
        return convert_messages(messages, plan=plan)

    monkeypatch.setattr(responses_utils, "convert_messages", spy)
    client = ResponsesModelClient(ModelRequestConfig(model="gpt-5.6-luna"), _config())
    for model in (None, "gpt-5.6-mini"):
        client._build_responses_request_body(
            messages="hello", tools=None, model=model, temperature=None, top_p=None, max_tokens=None, stop=None
        )

    assert [(plan.model, plan.rules.name) for plan in plans] == [("gpt-5.6-luna", "openai"), ("gpt-5.6-mini", "openai")]
    assert plans[0].options == client.model_client_config.extensions.responses
    assert plans[0].options is not client.model_client_config.extensions.responses
