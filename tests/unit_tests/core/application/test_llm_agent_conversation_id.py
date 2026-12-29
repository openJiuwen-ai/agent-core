# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for the default conversation id used when the caller passes none."""

from unittest.mock import AsyncMock

import pytest

from openjiuwen.core.application.llm_agent.llm_agent import LLMAgent, create_llm_agent_config
from openjiuwen.core.application.llm_agent.llm_agent import ensure_conversation_id
from openjiuwen.core.foundation.llm import BaseModelInfo, ModelConfig
from openjiuwen.core.single_agent.legacy import ControllerAgent

pytestmark = pytest.mark.asyncio


def _make_agent() -> LLMAgent:
    config = create_llm_agent_config(
        agent_id="agent",
        agent_version="1.0",
        description="test agent",
        workflows=[],
        plugins=[],
        model=ModelConfig(
            model_provider="OpenAI",
            model_info=BaseModelInfo(model="mock-model", api_base="https://mock.api", api_key="mock-key"),
        ),
        prompt_template=[{"role": "system", "content": "hi"}],
    )
    return LLMAgent(config)


class TestEnsureConversationId:
    def test_generates_a_distinct_id_per_call(self):
        first = ensure_conversation_id({"query": "a"})
        second = ensure_conversation_id({"query": "b"})

        assert first["conversation_id"] != second["conversation_id"]
        assert first["conversation_id"].startswith("session_")

    def test_keeps_the_callers_conversation_id(self):
        inputs = {"query": "a", "conversation_id": "conv-1"}

        assert ensure_conversation_id(inputs) is inputs

    def test_does_not_mutate_the_caller_inputs(self):
        inputs = {"query": "a"}

        ensure_conversation_id(inputs)

        assert "conversation_id" not in inputs


class TestInvokeConversationId:
    async def test_each_invoke_without_a_conversation_id_gets_its_own(self, monkeypatch):
        agent = _make_agent()
        seen = []
        cleaned = []

        async def fake_invoke(self, inputs, session=None):
            seen.append(inputs)
            return {"output": "ok"}

        async def fake_cleanup(conversation_id):
            cleaned.append(conversation_id)

        monkeypatch.setattr(ControllerAgent, "invoke", fake_invoke)
        monkeypatch.setattr(agent.controller, "cleanup_conversation", fake_cleanup)

        await agent.invoke({"query": "a"})
        await agent.invoke({"query": "b"})

        first, second = (item["conversation_id"] for item in seen)
        assert first != second
        assert first.startswith("session_")
        assert cleaned == [first, second]

    async def test_invoke_with_an_external_session_keeps_the_inputs_untouched(self, monkeypatch):
        agent = _make_agent()
        seen = []

        async def fake_invoke(self, inputs, session=None):
            seen.append(inputs)
            return {"output": "ok"}

        monkeypatch.setattr(ControllerAgent, "invoke", fake_invoke)

        await agent.invoke({"query": "a"}, session=AsyncMock())

        assert "conversation_id" not in seen[0]
