# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tests for passing the model's api_mode to the browser runtime's worker."""

from __future__ import annotations

import asyncio
import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from openjiuwen.core.foundation.llm import init_model
from openjiuwen.core.foundation.llm.model_clients.openai_model_client import OpenAIModelClient
from openjiuwen.core.foundation.llm.model_clients.responses_model_client import ResponsesModelClient
from openjiuwen.core.foundation.llm.schema.config import LLMApiMode
from openjiuwen.core.foundation.tool import McpServerConfig
from openjiuwen.harness.subagents.browser_agent import create_browser_agent
from openjiuwen.harness.tools.browser_move.playwright_runtime.config import (
    BrowserRunGuardrails,
    build_runtime_settings,
)
from openjiuwen.harness.tools.browser_move.playwright_runtime.runtime import BrowserAgentRuntime


def _mcp_config() -> McpServerConfig:
    return McpServerConfig(
        server_id="test-api-mode",
        server_name="test-api-mode",
        server_path="stdio://playwright",
        client_type="stdio",
        params={"cwd": "."},
    )


def _runtime(**kwargs) -> BrowserAgentRuntime:
    return BrowserAgentRuntime(
        provider="openai",
        api_key="test-key",
        api_base="https://example.invalid/v1",
        model_name="test-model",
        mcp_cfg=_mcp_config(),
        guardrails=BrowserRunGuardrails(max_steps=3, max_failures=1, timeout_s=30, retry_once=False),
        **kwargs,
    )


def _worker_after_start(runtime: BrowserAgentRuntime):
    service = runtime.service
    with patch.object(service, "ensure_runtime_ready", AsyncMock()):
        asyncio.run(service.ensure_started())
    return service._browser_agent


@pytest.mark.parametrize(
    ("mode_kwargs", "expected_mode", "expected_client"),
    [({"api_mode": "responses"}, LLMApiMode.Responses, ResponsesModelClient), ({}, None, OpenAIModelClient)],
    ids=["responses", "unset"],
)
def test_runtime_api_mode_reaches_the_worker_model(mode_kwargs, expected_mode, expected_client) -> None:
    worker = _worker_after_start(_runtime(**mode_kwargs))

    assert worker.config.model_client_config.api_mode == expected_mode
    assert type(worker.get_llm()._client) is expected_client


@pytest.mark.parametrize(("env", "expected"), [({"MODEL_API_MODE": "responses"}, "responses"), ({}, None)])
def test_build_runtime_settings_reads_model_api_mode(env, expected) -> None:
    # The browser MCP server runs in its own process and builds its worker from the environment.
    with patch.dict(os.environ, env, clear=True):
        assert build_runtime_settings().api_mode == expected


def test_build_runtime_settings_refuses_an_unknown_model_api_mode() -> None:
    # Refused up front, naming the variable, rather than when the first browser task builds the worker.
    with patch.dict(os.environ, {"MODEL_API_MODE": "response"}, clear=True):
        with pytest.raises(ValueError, match="Unsupported MODEL_API_MODE 'response'"):
            build_runtime_settings()


def test_create_browser_agent_passes_the_model_api_mode_to_the_runtime() -> None:
    model = init_model(
        provider="OpenAI",
        model_name="test-model",
        api_key="test-key",
        api_base="https://example.invalid/v1",
        api_mode="responses",
    )
    with patch("openjiuwen.harness.subagents.browser_agent.BrowserAgentRuntime") as runtime_cls, patch(
        "openjiuwen.harness.subagents.browser_agent.build_browser_runtime_tools", return_value=[]
    ), patch("openjiuwen.harness.subagents.browser_agent.create_deep_agent", return_value=MagicMock()):
        create_browser_agent(model)

    assert runtime_cls.call_args.kwargs["api_mode"] == LLMApiMode.Responses
