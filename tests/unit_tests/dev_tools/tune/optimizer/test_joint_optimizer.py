# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""JointOptimizer binds copies of an agent's model calls, real model included."""

import os

import pytest

from openjiuwen.core.foundation.llm import ModelClientConfig, ModelRequestConfig
from openjiuwen.core.single_agent.legacy import LLMCallConfig
from openjiuwen.dev_tools.tune import create_chat_agent, create_chat_agent_config
from openjiuwen.dev_tools.tune.optimizer.joint_optimizer import JointOptimizer

os.environ.setdefault("LLM_SSL_VERIFY", "false")
os.environ.setdefault("IS_SENSITIVE", "false")

_MODEL_REQUEST_CONFIG = ModelRequestConfig(model="gpt-3.5-turbo")


@pytest.mark.parametrize("client", [
    pytest.param({"client_provider": "OpenAI", "api_base": "https://mock.api/v1"}, id="openai"),
    pytest.param({"client_provider": "Anthropic", "api_base": "https://mock.api"}, id="anthropic"),
])
def test_binding_copies_a_chat_agent_s_model_calls(client):
    """Trainer.train binds the optimizer before its first request; binding deep-copies each call and its model."""
    model_client_config = ModelClientConfig(api_key="sk-fake", verify_ssl=False, **client)
    agent = create_chat_agent(create_chat_agent_config(
        agent_id="joint_optimizer_test_agent", agent_version="1.0.0", description="test",
        model=LLMCallConfig(model=_MODEL_REQUEST_CONFIG, model_client=model_client_config,
                            system_prompt=[{"role": "system", "content": "You are a test assistant."}]),
    ))
    calls = agent.get_llm_calls()
    optimizer = JointOptimizer(_MODEL_REQUEST_CONFIG, model_client_config, num_examples=0)

    optimizer.bind_parameter(calls)

    assert set(optimizer.parameters()) == set(calls)
