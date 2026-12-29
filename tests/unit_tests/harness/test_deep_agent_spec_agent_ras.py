# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""DeepAgentSpec.agent_ras JSON round-trip and resolve_parts forwarding."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.harness.rails.agent_ras_rail import AgentRASRail
from openjiuwen.harness.schema.deep_agent_spec import DeepAgentSpec

pytestmark = pytest.mark.level0

_HOST_RAS = {
    "enabled": True,
    "detectors": {"repeat_tool": {"enabled": False}},
    "recovery": {"notify_user_on_warning": False},
}


def _spec(**kwargs) -> DeepAgentSpec:
    return DeepAgentSpec(
        card=AgentCard(name="ras_spec"),
        auto_create_workspace=False,
        **kwargs,
    )


def test_deep_agent_spec_agent_ras_defaults_to_none() -> None:
    spec = DeepAgentSpec()
    assert spec.agent_ras is None
    restored = DeepAgentSpec.model_validate_json(spec.model_dump_json())
    assert restored.agent_ras is None


def test_deep_agent_spec_preserves_agent_ras_dict_across_json() -> None:
    spec = DeepAgentSpec(agent_ras=_HOST_RAS)
    restored = DeepAgentSpec.model_validate_json(spec.model_dump_json())
    assert restored.agent_ras == _HOST_RAS


def test_deep_agent_spec_preserves_agent_ras_false_across_json() -> None:
    spec = DeepAgentSpec(agent_ras=False)
    restored = DeepAgentSpec.model_validate_json(spec.model_dump_json())
    assert restored.agent_ras is False


def test_deep_agent_spec_forwards_agent_ras_to_resolve_parts() -> None:
    spec = _spec(agent_ras=_HOST_RAS)
    with patch(
        "openjiuwen.harness.factory.resolve_deep_agent_parts",
        return_value=object(),
    ) as resolve_parts:
        spec.resolve_parts()
    assert resolve_parts.call_args.kwargs["agent_ras"] == _HOST_RAS


def test_resolve_parts_default_agent_ras_still_mounts_rail() -> None:
    parts = _spec().resolve_parts()
    assert parts.agent_ras_setting is None
    assert any(isinstance(rail, AgentRASRail) for rail in parts.rails)


def test_resolve_parts_agent_ras_false_disables_rail() -> None:
    parts = _spec(agent_ras=False).resolve_parts()
    assert parts.agent_ras_setting is False
    assert not any(isinstance(rail, AgentRASRail) for rail in parts.rails)


def test_resolve_parts_agent_ras_dict_applies_host_overrides() -> None:
    parts = _spec(agent_ras=_HOST_RAS).resolve_parts()
    assert parts.agent_ras_setting == _HOST_RAS
    rail = next(rail for rail in parts.rails if isinstance(rail, AgentRASRail))
    assert rail._config.detectors.repeat_tool.enabled is False
    assert rail._config.recovery.notify_user_on_warning is False
