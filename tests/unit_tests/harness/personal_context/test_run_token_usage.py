# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Verify PCS accounting through model callbacks and real fetch rounds."""

from types import SimpleNamespace

import pytest

from openjiuwen.core.context_engine.context.compression_scope import context_compression_operation
from openjiuwen.core.foundation.llm import AssistantMessage, Model, ModelClientConfig, ModelRequestConfig
from openjiuwen.core.foundation.llm import model as model_module
from openjiuwen.core.foundation.llm.schema.message import UsageMetadata
from openjiuwen.core.runner.callback.events import LLMCallEvents
from openjiuwen.core.runner.callback.utils import trigger
from openjiuwen.harness.personal_context._run_token_usage import (
    model_usage_phase, run_usage_scope, summarize_run_usage,
)


def _summary(total, *, estimated=False, incomplete=False):
    return {"total_tokens": total, "has_estimate": estimated, "incomplete": incomplete}


def _model_config():
    return ModelClientConfig(client_provider="OpenAI", api_base="https://example.invalid/v1", api_key="test-key")


def _build_model(monkeypatch, *, invoke=None, stream=None):
    monkeypatch.setattr(model_module, "create_model_client", lambda **_: SimpleNamespace(invoke=invoke, stream=stream))
    return Model(_model_config(), ModelRequestConfig(model="configured-model"))


@pytest.mark.asyncio
async def test_invoke_counts_provider_total_once_and_records_routed_retry(monkeypatch):
    async def invoke(**_kwargs):
        for model in ("first-route", "backup-route"):
            await trigger(LLMCallEvents.LLM_ROUTE_ATTEMPT, route_metadata={"provider": "OpenAI", "model_name": model})
        usage = UsageMetadata(input_tokens=20, output_tokens=5, total_tokens=28, cache_tokens=10, reasoning_tokens=2)
        await trigger(LLMCallEvents.LLM_OUTPUT, usage=usage)
        return AssistantMessage(content="response", usage_metadata=usage, response_model="backup-model-version")

    model = _build_model(monkeypatch, invoke=invoke)
    run = {}
    with run_usage_scope(run), model_usage_phase("agent"):
        assert (await model.invoke(messages="request")).content == "response"
    assert summarize_run_usage(run)[0] == _summary(28, incomplete=True)
    by_model = {group["model"]: group for group in summarize_run_usage(run)[1]}
    assert by_model["first-route"]["incomplete_attempts"] == 1
    assert by_model["backup-model-version"]["actual_tokens"] == 28
    assert by_model["backup-model-version"]["incomplete_attempts"] == 0


@pytest.mark.asyncio
async def test_usage_estimates_skip_tools_and_default_zero_is_not_actual(monkeypatch):
    async def invoke(**_kwargs):
        return AssistantMessage(content="estimated text", usage_metadata=UsageMetadata())

    model = _build_model(monkeypatch, invoke=invoke)
    run = {}
    with run_usage_scope(run), model_usage_phase("semantic_enrichment"):
        await model.invoke(messages="short prompt")
    summary, groups = summarize_run_usage(run)
    assert summary == _summary(8, estimated=True)
    assert groups[0]["actual_tokens"] == 0

    run = {}
    with run_usage_scope(run), model_usage_phase("agent"):
        with context_compression_operation("test-operation"):
            await model.invoke(messages="short prompt", tools=[{"type": "function"}])
    summary, groups = summarize_run_usage(run)
    assert summary == _summary(4, estimated=True, incomplete=True)
    assert groups[0]["phase"] == "compression"


