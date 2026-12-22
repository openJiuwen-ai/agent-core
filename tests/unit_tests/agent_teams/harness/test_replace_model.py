# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Replacing the model of a team member runtime."""

from __future__ import annotations

import pytest

from openjiuwen.agent_teams.harness import NativeHarness, TeamHarness
from openjiuwen.harness.schema.deep_agent_spec import DeepAgentSpec, TeamModelConfig

pytestmark = [pytest.mark.level1, pytest.mark.asyncio]


def _model(name: str, endpoint: str = "http://models.invalid/v1") -> TeamModelConfig:
    return TeamModelConfig.model_validate(
        {
            "model_client_config": {
                "client_provider": "OpenAI",
                "api_key": "test-key",
                "api_base": endpoint,
                "model_name": name,
            },
            "model_request_config": {"model": name},
        }
    )


def _spec(model: TeamModelConfig) -> DeepAgentSpec:
    return DeepAgentSpec.model_validate({"model": model, "enable_task_loop": True})


def _rail_types(harness: NativeHarness) -> list[str]:
    return sorted(type(rail).__name__ for rail in harness._registered_rails)


async def _initialised(model: TeamModelConfig) -> NativeHarness:
    harness = NativeHarness(_spec(model))
    await harness.ensure_initialized()
    return harness


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("model-b", "http://models.invalid/v1"),
        ("model-c", "http://other.invalid/v1"),
    ],
    ids=["same-endpoint", "other-endpoint"],
)
async def test_replace_model_changes_the_client_and_keeps_every_rail(first, second):
    harness = await _initialised(_model("model-a"))
    rails_before = _rail_types(harness)

    harness.replace_model(_model(first, second))

    assert harness.model == first
    client = harness._react_agent._llm
    assert client.model_config.model_name == first
    assert client.model_client_config.api_base == second
    assert _rail_types(harness) == rails_before
    assert harness._pending_rails == []


async def test_replace_model_twice_on_one_endpoint_does_not_keep_the_first_client():
    harness = await _initialised(_model("model-a"))

    harness.replace_model(_model("model-b"))
    harness.replace_model(_model("model-c"))

    # ``DeepAgent.configure`` alone leaves the client of the first switch in place here.
    assert harness._react_agent._llm.model_config.model_name == "model-c"
    assert harness.model == "model-c"


async def test_replace_model_before_the_first_initialisation_is_kept():
    """Replacing the model before the first initialisation is not undone by it."""
    harness = NativeHarness(_spec(_model("model-a")))

    harness.replace_model(_model("model-b"))
    assert harness.model == "model-b"
    await harness.ensure_initialized()

    assert harness.model == "model-b"
    assert harness._pending_rails == []


async def test_full_reconfigure_queues_a_duplicate_rail_while_replace_model_does_not():
    from dataclasses import replace

    replaced = await _initialised(_model("model-a"))
    replaced.replace_model(_model("model-b"))
    assert replaced._pending_rails == []

    reconfigured = await _initialised(_model("model-a"))
    reconfigured.configure(replace(reconfigured.deep_config, model=_model("model-b").build(), rails=[]))
    assert [type(rail).__name__ for rail in reconfigured._pending_rails] == ["TaskCompletionRail"]


async def test_replace_model_uses_a_client_built_beforehand():
    """The in-place switch builds every client before it changes anything."""
    harness = await _initialised(_model("model-a"))
    client = _model("model-b").build()

    harness.replace_model(_model("model-b"), client=client)

    assert harness._react_agent._llm is client
    assert harness.model == "model-b"


async def test_team_harness_replace_model_updates_the_spec_and_the_native():
    class _Native:
        def __init__(self) -> None:
            self.calls: list[tuple[TeamModelConfig, object]] = []

        def replace_model(self, model: TeamModelConfig, client: object = None, **_) -> None:
            self.calls.append((model, client))

    harness = TeamHarness(_spec(_model("model-a")), None, None, role=None, member_name="member")
    native = _Native()
    harness._native = native
    client = _model("model-b").build()

    harness.replace_model(_model("model-b"), client=client)

    assert harness.agent_spec.model.model_client_config.model_name == "model-b"
    assert [model.model_client_config.model_name for model, _ in native.calls] == ["model-b"]
    assert native.calls[0][1] is client
