# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Builders that make a model from ``model_info`` put ``api_mode`` in the client config, not the request."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from openjiuwen.core.application.llm_agent.llm_controller import LLMController
from openjiuwen.core.application.workflow_agent.workflow_event_handler import IntentDetector
from openjiuwen.core.controller.legacy.utils import ReasonerUtils
from openjiuwen.core.foundation.llm import BaseModelInfo, ModelConfig
from openjiuwen.core.foundation.llm.model_clients.openai_model_client import OpenAIModelClient
from openjiuwen.core.foundation.llm.model_clients.responses_model_client import ResponsesModelClient
from openjiuwen.core.foundation.llm.schema.config import LLMApiMode
from openjiuwen.core.foundation.llm.schema.mode_info import split_api_mode
from openjiuwen.core.runner import Runner
from openjiuwen.core.single_agent.legacy.react_agent import LegacyReActAgent


def test_split_api_mode_takes_api_mode_out_of_the_extras() -> None:
    extras = {"api_mode": "responses", "reasoning_effort": "high"}
    assert split_api_mode(extras) == ("responses", {"reasoning_effort": "high"})
    # The caller's dict is left as it was.
    assert extras == {"api_mode": "responses", "reasoning_effort": "high"}
    assert split_api_mode({"reasoning_effort": "high"}) == (None, {"reasoning_effort": "high"})
    assert split_api_mode(None) == (None, {})


async def _controller_model(model_config: ModelConfig):
    return await LLMController._get_model(SimpleNamespace(config=SimpleNamespace(model=model_config)))


async def _legacy_react_model(model_config: ModelConfig):
    return LegacyReActAgent._get_llm(SimpleNamespace(_llm=None, agent_config=SimpleNamespace(model=model_config)))


_SHARED_BUILDERS = [
    pytest.param(_controller_model, id="llm_controller"),
    pytest.param(IntentDetector.get_model, id="workflow_event_handler"),
    pytest.param(ReasonerUtils.get_model, id="controller_legacy_utils"),
]
_BUILDERS = [
    *_SHARED_BUILDERS,
    pytest.param(_legacy_react_model, id="legacy_react_agent"),
]


def _model_config(api_key: str | None = None, **extras) -> ModelConfig:
    # A key of its own per test: three of the builders share models through Runner.resource_mgr.
    return ModelConfig(
        model_provider="OpenAI",
        model_info=BaseModelInfo(
            api_key=api_key or f"sk-{uuid.uuid4().hex}",
            api_base="https://example.invalid/v1",
            model="test-model",
            **extras,
        ),
    )


@pytest.mark.parametrize("build", _BUILDERS)
@pytest.mark.parametrize(
    ("mode_extras", "expected_mode", "expected_client"),
    [({"api_mode": "responses"}, LLMApiMode.Responses, ResponsesModelClient), ({}, None, OpenAIModelClient)],
    ids=["responses", "unset"],
)
@pytest.mark.asyncio
async def test_api_mode_in_model_info_chooses_the_client(build, mode_extras, expected_mode, expected_client) -> None:
    model_config = _model_config(reasoning_effort="high", **mode_extras)
    model = await build(model_config)
    Runner.resource_mgr.remove_model(model_id=model.model_client_config.client_id)

    assert model.model_client_config.api_mode == expected_mode
    assert type(model._client) is expected_client
    request_extras = model.model_config.model_extra or {}
    assert "api_mode" not in request_extras
    assert request_extras.get("reasoning_effort") == "high"


@pytest.mark.parametrize("build", _SHARED_BUILDERS)
@pytest.mark.parametrize("responses_first", [False, True], ids=["chat_first", "responses_first"])
@pytest.mark.asyncio
async def test_shared_model_cache_separates_api_modes(build, responses_first) -> None:
    chat = _model_config()
    key = chat.model_info.api_key
    responses = _model_config(api_key=key, api_mode="responses")
    configs = [chat, responses]
    if responses_first:
        configs.reverse()

    ids = set()
    try:
        for config in configs:
            model = await build(config)
            ids.add(model.model_client_config.client_id)
            expected = ResponsesModelClient if config is responses else OpenAIModelClient
            assert type(model._client) is expected

        assert len(ids) == 2
        enum_model = await build(_model_config(api_key=key, api_mode=LLMApiMode.Responses))
        ids.add(enum_model.model_client_config.client_id)
        assert type(enum_model._client) is ResponsesModelClient
        assert len(ids) == 2
    finally:
        for model_id in ids:
            Runner.resource_mgr.remove_model(model_id=model_id)
