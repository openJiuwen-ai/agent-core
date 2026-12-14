# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""ContextEngineConfig persistence tests for DeepAgentSpec."""

import pytest

from openjiuwen.core.context_engine import ContextEngineConfig
from openjiuwen.core.foundation.llm import ModelRequestConfig
from openjiuwen.core.session.agent import Session
from openjiuwen.core.single_agent import AgentCard
from openjiuwen.core.single_agent.agents.react_agent import (
    ReActAgent,
    ReActAgentConfig,
)
from openjiuwen.harness.schema.deep_agent_spec import DeepAgentSpec


def test_context_engine_config_restores_typed_config() -> None:
    spec = DeepAgentSpec(
        context_engine_config=ContextEngineConfig(
            context_window_tokens=60000,
            enable_reload=True,
            enable_context_debug=True,
        )
    )

    restored = DeepAgentSpec.model_validate_json(spec.model_dump_json())

    assert isinstance(restored.context_engine_config, ContextEngineConfig)
    assert restored.context_engine_config.context_window_tokens == 60000
    assert restored.context_engine_config.enable_reload is True
    assert restored.context_engine_config.enable_context_debug is True


def test_context_engine_config_accepts_serialized_dict() -> None:
    spec = DeepAgentSpec.model_validate(
        {"context_engine_config": {"context_window_tokens": 120000}}
    )

    assert isinstance(spec.context_engine_config, ContextEngineConfig)
    assert spec.context_engine_config.context_window_tokens == 120000


@pytest.mark.asyncio
async def test_restored_config_reaches_session_model_context() -> None:
    """Exercise the same spec → ReAct config → Context creation boundary."""
    config = DeepAgentSpec.model_validate(
        {"context_engine_config": {"context_window_tokens": 60000}}
    ).context_engine_config
    react_config = ReActAgentConfig(context_engine_config=config)
    react_config.model_config_obj = ModelRequestConfig(model_name="deepseek-v4-flash")
    agent = ReActAgent(AgentCard(name="member", description="test"))
    agent.configure(react_config)

    context = await agent.context_engine.create_context(
        session=Session(session_id="member-context-window-test")
    )

    assert context._context_window_tokens == 60000
