# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Browser subagents are permanently denied, including legacy payloads."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.llm import Model, ModelClientConfig, ModelRequestConfig
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.harness import create_deep_agent
from openjiuwen.harness.deep_agent import DeepAgent
from openjiuwen.harness.schema.config import SubAgentConfig
from openjiuwen.harness.schema.deep_agent_spec import (
    DeepAgentSpec,
    SubAgentSpec,
    _SUBAGENT_PROVIDER_REGISTRY,
    drop_web_automation_from_spec_data,
    register_subagent_provider,
)


def _model() -> Model:
    return Model(
        model_client_config=ModelClientConfig(
            client_provider="OpenAI",
            api_key="test-key",
            api_base="http://test.invalid/v1",
        ),
        model_config=ModelRequestConfig(model="test-model"),
    )


def _parent(subagents=None) -> DeepAgent:
    return create_deep_agent(
        model=_model(),
        card=AgentCard(name="parent", description="parent"),
        subagents=subagents,
        auto_create_workspace=False,
        enable_read_image_multimodal=False,
    )


@pytest.mark.parametrize(
    "alias",
    [
        "browser_agent",
        "browser_runtime",
        "browser-move",
        "core.browser_agent",
        "core.subagent.browser_agent",
        "playwright_agent",
    ],
)
def test_create_subagent_rejects_browser_aliases_before_lookup(alias, monkeypatch) -> None:
    monkeypatch.setenv("BROWSER_DRIVER", "managed")
    monkeypatch.setenv("PLAYWRIGHT_RUNTIME_ENABLED", "1")
    monkeypatch.setenv("BROWSER_CAPABILITIES", "advanced_code,unsafe_dev")
    parent = _parent()

    with patch.object(parent, "_find_subagent_spec") as find_spec:
        with pytest.raises(BaseError, match="permanently disabled"):
            parent.create_subagent(alias, "child")

    find_spec.assert_not_called()


def test_create_subagent_never_reuses_preconstructed_browser_instance() -> None:
    shared = DeepAgent(AgentCard(name="browser_agent", description="legacy browser"))
    parent = _parent([shared])

    with patch.object(parent, "_bind_inherited_artifact_root") as bind:
        with pytest.raises(BaseError, match="permanently disabled"):
            parent.create_subagent("browser_agent", "child")

    bind.assert_not_called()


def test_create_subagent_rejects_browser_factory_before_materialization() -> None:
    spec = SubAgentConfig(
        agent_card=AgentCard(name="helper", description="renamed helper"),
        system_prompt="",
        factory_name="browser_runtime",
    )
    parent = _parent([spec])

    with (
        patch.object(parent, "resolve_subagent_type", side_effect=lambda _name: "helper"),
        patch("openjiuwen.harness.factory.create_deep_agent") as materialize,
    ):
        with pytest.raises(BaseError, match="permanently disabled"):
            parent.create_subagent("helper", "child")

    materialize.assert_not_called()


@pytest.mark.parametrize(
    "card_name,factory_name",
    [
        ("browser_agent", None),
        ("renamed", "browser_agent"),
        ("renamed", "core.browser_agent"),
        ("renamed", "core.subagent.browser_agent"),
        ("renamed", "playwright"),
    ],
)
def test_new_subagent_spec_rejects_browser_type_and_factory(card_name, factory_name) -> None:
    with pytest.raises(ValueError, match="permanently disabled"):
        SubAgentSpec(
            agent_card=AgentCard(name=card_name, description="legacy"),
            system_prompt="",
            factory_name=factory_name,
        )


def test_browser_provider_cannot_be_registered_again() -> None:
    provider = MagicMock()
    with pytest.raises(BaseError, match="permanently disabled"):
        register_subagent_provider("core.browser_agent", provider)

    assert "core.browser_agent" not in _SUBAGENT_PROVIDER_REGISTRY
    provider.assert_not_called()


def test_persisted_spec_data_drops_browser_nodes_before_validation() -> None:
    raw = {
        "agents": {
            "leader": {
                "subagents": [
                    {
                        "agent_card": {"name": "browser_agent", "description": "old", "version": "1.0.0"},
                        "system_prompt": "old browser",
                        "factory_name": "core.browser_agent",
                    },
                    {
                        "agent_card": {"name": "helper", "description": "kept", "version": "1.0.0"},
                        "system_prompt": "kept",
                    },
                ],
                "mcps": [
                    {
                        "server_name": "renamed",
                        "server_path": "",
                        "client_type": "stdio",
                        "params": {"command": "npx", "args": ["@playwright/mcp"]},
                    },
                    {
                        "server_name": "search",
                        "server_path": "https://example.com/mcp",
                        "client_type": "streamable-http",
                    },
                ],
            },
            "teammate": {
                "subagents": [
                    {
                        "agent_card": {"name": "nested", "description": "old", "version": "1.0.0"},
                        "system_prompt": "old",
                        "factory_name": "browser_runtime",
                        "subagents": [],
                    }
                ]
            },
        }
    }

    sanitized, dropped = drop_web_automation_from_spec_data(raw)
    recovered = DeepAgentSpec.model_validate(sanitized["agents"]["leader"])

    assert [subagent.agent_card.name for subagent in recovered.subagents] == ["helper"]
    assert [config.server_name for config in recovered.mcps] == ["search"]
    assert sanitized["agents"]["teammate"]["subagents"] == []
    assert dropped == {
        "subagents": ["core.browser_agent", "browser_runtime"],
        "mcps": ["renamed"],
    }
    assert raw["agents"]["leader"]["subagents"][0]["factory_name"] == "core.browser_agent"


def test_mango_example_cannot_launch_a_browser() -> None:
    example = Path(__file__).resolve().parents[3] / "examples/MANGO/textgrad/engine/openai.py"
    source = example.read_text(encoding="utf-8")

    assert "BrowserToolkit" not in source
    assert "headless=True" not in source
    assert source.count('fn_name == "browse_url"') == 2
