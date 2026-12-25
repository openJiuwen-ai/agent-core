# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Tests for hot-updatable TeamAgentSpec capability overlays."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from openjiuwen.agent_teams.models.pool import ModelPoolEntry, ModelRouterConfig
from openjiuwen.agent_teams.schema.blueprint import TeamAgentSpec
from openjiuwen.agent_teams.schema.deep_agent_spec import DeepAgentSpec, TeamModelConfig
from openjiuwen.agent_teams.schema.runtime_capabilities import (
    apply_runtime_capabilities,
    apply_runtime_capabilities_inplace,
    resolve_effective_model_pool,
)
from openjiuwen.core.foundation.llm.schema.config import ModelClientConfig


def _model(name: str) -> TeamModelConfig:
    return TeamModelConfig(
        model_client_config=ModelClientConfig(
            client_provider="OpenAI",
            api_key="k",
            api_base="http://localhost",
            model_name=name,
            verify_ssl=False,
        )
    )


def _spec(
    *,
    leader_model: str,
    leader_skills: list[str] | None,
    teammate_skills: list[str] | None = None,
    pool: list[str] | None = None,
) -> TeamAgentSpec:
    agents = {
        "leader": DeepAgentSpec(model=_model(leader_model), skills=leader_skills),
        "teammate": DeepAgentSpec(skills=teammate_skills),
    }
    entries = [
        ModelPoolEntry(
            model_name=name,
            api_key="k",
            api_base_url="http://localhost",
            api_provider="OpenAI",
        )
        for name in (pool or [])
    ]
    return TeamAgentSpec(
        team_name="demo",
        agents=agents,
        model_pool=entries,
        model_pool_strategy="by_model_name" if entries else "round_robin",
    )


def test_apply_runtime_capabilities_overlays_model_and_skills():
    base = _spec(leader_model="old-model", leader_skills=["alpha"], teammate_skills=["alpha"])
    runtime = _spec(
        leader_model="new-model",
        leader_skills=["alpha", "beta"],
        teammate_skills=["gamma"],
        pool=["new-model"],
    )

    merged = apply_runtime_capabilities(base, runtime)

    assert merged is not base
    assert base.agents["leader"].model.model_client_config.model_name == "old-model"
    assert merged.agents["leader"].model.model_client_config.model_name == "new-model"
    assert merged.agents["leader"].skills == ["alpha", "beta"]
    assert merged.agents["teammate"].skills == ["gamma"]
    assert [entry.model_name for entry in merged.model_pool] == ["new-model"]
    assert merged.model_pool_strategy == "by_model_name"
    assert merged.team_name == "demo"


def test_apply_runtime_capabilities_preserves_base_only_agent_keys():
    base = _spec(leader_model="old-model", leader_skills=["alpha"])
    base.agents["alice"] = DeepAgentSpec(skills=["kept"])
    runtime = _spec(leader_model="new-model", leader_skills=["beta"])

    merged = apply_runtime_capabilities(base, runtime)

    assert "alice" in merged.agents
    assert merged.agents["alice"].skills == ["kept"]
    assert merged.agents["leader"].skills == ["beta"]


def test_apply_runtime_capabilities_inplace_mutates_target():
    target = _spec(leader_model="old-model", leader_skills=["alpha"])
    runtime = _spec(leader_model="new-model", leader_skills=["beta"], pool=["new-model"])

    result = apply_runtime_capabilities_inplace(target, runtime)

    assert result is target
    assert target.agents["leader"].model.model_client_config.model_name == "new-model"
    assert target.agents["leader"].skills == ["beta"]
    assert [entry.model_name for entry in target.model_pool] == ["new-model"]


def test_resolve_effective_model_pool_expands_router():
    tip = TeamAgentSpec(
        team_name="demo",
        agents={"leader": DeepAgentSpec()},
        model_router=ModelRouterConfig(
            api_base_url="http://router",
            api_key="k",
            api_provider="OpenAI",
            model_names=["a", "b"],
        ),
    )

    pool, strategy = resolve_effective_model_pool(tip)

    assert strategy == "router"
    assert [entry.model_name for entry in pool] == ["a", "b"]
    assert tip.model_pool == []


def test_apply_runtime_capabilities_copies_router_sourcing():
    base = _spec(leader_model="old-model", leader_skills=["alpha"], pool=["old-model"])
    runtime = TeamAgentSpec(
        team_name="demo",
        agents={"leader": DeepAgentSpec(model=_model("routed"), skills=["beta"])},
        model_router=ModelRouterConfig(
            api_base_url="http://router",
            api_key="k",
            api_provider="OpenAI",
            model_names=["routed"],
        ),
    )

    merged = apply_runtime_capabilities(base, runtime)
    pool, strategy = resolve_effective_model_pool(merged)

    assert merged.model_pool == []
    assert merged.model_router is not None
    assert strategy == "router"
    assert [entry.model_name for entry in pool] == ["routed"]
    assert merged.agents["leader"].skills == ["beta"]


def test_refresh_context_member_model_from_pool_picks_up_tip_credentials():
    from openjiuwen.agent_teams.agent.team_agent import TeamAgent
    from openjiuwen.agent_teams.schema.team import TeamRole, TeamRuntimeContext, TeamSpec

    stale = TeamModelConfig(
        model_client_config=ModelClientConfig(
            client_provider="OpenAI",
            api_key="old-key",
            api_base="http://old",
            model_name="shared-model",
            verify_ssl=False,
        )
    )
    ctx = TeamRuntimeContext(
        role=TeamRole.LEADER,
        member_name="leader",
        desc="leader",
        team_spec=TeamSpec(
            team_name="demo",
            display_name="demo",
            leader_member_name="leader",
            model_pool=[
                ModelPoolEntry(
                    model_name="shared-model",
                    api_key="new-key",
                    api_base_url="http://new",
                    api_provider="OpenAI",
                )
            ],
            model_pool_strategy="by_model_name",
        ),
        member_model=stale,
    )

    TeamAgent._refresh_context_member_model_from_pool(ctx)

    assert ctx.member_model is not None
    assert ctx.member_model.model_client_config.api_key == "new-key"
    assert ctx.member_model.model_client_config.api_base == "http://new"


def test_refresh_context_member_model_clears_when_pool_empty():
    from openjiuwen.agent_teams.agent.team_agent import TeamAgent
    from openjiuwen.agent_teams.schema.team import TeamRole, TeamRuntimeContext, TeamSpec

    ctx = TeamRuntimeContext(
        role=TeamRole.LEADER,
        member_name="leader",
        desc="leader",
        team_spec=TeamSpec(
            team_name="demo",
            display_name="demo",
            leader_member_name="leader",
            model_pool=[],
        ),
        member_model=_model("stale"),
    )

    TeamAgent._refresh_context_member_model_from_pool(ctx)

    assert ctx.member_model is None


def test_team_harness_refresh_agent_spec_merges_model_only():
    from openjiuwen.agent_teams.harness.team_harness import TeamHarness
    from openjiuwen.agent_teams.schema.deep_agent_spec import RailSpec, WorkspaceSpec
    from openjiuwen.agent_teams.schema.team import TeamRole

    raw = _spec(leader_model="old-model", leader_skills=None).agents["leader"]
    # The harness blueprint is the setup-time derived spec (resolved workspace,
    # cwd, task loop, team rails) — NOT the raw per-member spec.
    derived = raw.model_copy(
        update={
            "workspace": WorkspaceSpec(root_path="/team/leader", stable_base=False),
            "cwd": "/team/leader/cwd",
            "enable_task_loop": True,
            "rails": [RailSpec(type="core.team.policy")],
            "skills": [],
        }
    )
    harness = TeamHarness(derived, None, None, role=TeamRole.LEADER, member_name=None)

    refreshed = _spec(leader_model="new-model", leader_skills=["beta"]).agents["leader"]
    harness.refresh_agent_spec(refreshed)

    assert harness._agent_spec is not refreshed
    assert harness._agent_spec.model.model_client_config.model_name == "new-model"
    # Derived fields survive the merge — a wholesale replacement would strip
    # the team rails / resolved workspace on the next native rebuild.
    assert harness._agent_spec.rails == derived.rails
    assert harness._agent_spec.cwd == "/team/leader/cwd"
    assert harness._agent_spec.workspace == derived.workspace
    assert harness._agent_spec.enable_task_loop is True
    # Top-level skills stay suppressed: the team skill rail owns the allow-list.
    assert harness._agent_spec.skills == []


def test_team_harness_refresh_agent_spec_keeps_blueprint_when_model_none():
    from openjiuwen.agent_teams.harness.team_harness import TeamHarness
    from openjiuwen.agent_teams.schema.team import TeamRole

    initial = _spec(leader_model="old-model", leader_skills=None).agents["leader"]
    harness = TeamHarness(initial, None, None, role=TeamRole.LEADER, member_name=None)

    harness.refresh_agent_spec(_spec(leader_model="new-model", leader_skills=None).agents["teammate"])

    # A teammate-less spec (model=None) carries no credential refresh; the
    # blueprint must stay untouched instead of being replaced by a bare spec.
    assert harness._agent_spec is initial
    assert harness._agent_spec.model.model_client_config.model_name == "old-model"


def test_apply_runtime_capabilities_refreshes_leader_harness_spec():
    from openjiuwen.agent_teams.agent.team_agent import TeamAgent
    from openjiuwen.agent_teams.schema.team import TeamRole

    mounted = _spec(leader_model="old-model", leader_skills=None, pool=["old-model"])
    runtime = _spec(leader_model="new-model", leader_skills=None, pool=["new-model"])
    refreshed: list[object] = []
    agent = SimpleNamespace(
        spec=mounted,
        role=TeamRole.LEADER,
        runtime_context=None,
        harness=SimpleNamespace(refresh_agent_spec=refreshed.append),
        _configurator=SimpleNamespace(model_allocator=None),
        update_model_pool=lambda pool: None,
        _refresh_context_member_model_from_pool=lambda ctx: None,
        _member_name=lambda: "leader",
    )

    TeamAgent.apply_runtime_capabilities(agent, runtime)

    assert refreshed == [mounted.agents["leader"]]
    assert (
        mounted.agents["leader"].model.model_client_config.model_name == "new-model"
    )


def test_team_harness_uses_refreshed_spec_on_next_run_once(monkeypatch):
    from openjiuwen.agent_teams.harness import team_harness as harness_module
    from openjiuwen.agent_teams.schema.team import TeamRole

    created: list[object] = []

    class _FakeNative:
        def __init__(self, agent_spec, build_context):
            self.spec = agent_spec
            created.append(agent_spec)

        async def run_once(self, content, *, session=None):
            return {"ok": True, "spec": self.spec}

    monkeypatch.setattr(harness_module, "NativeHarness", _FakeNative)
    monkeypatch.setattr(
        harness_module.kv_cache_hooks, "on_harness_session_created", lambda *a, **k: None
    )

    async def _after_finished(*args, **kwargs):
        return None

    monkeypatch.setattr(
        harness_module.kv_cache_hooks, "after_harness_session_finished", _after_finished
    )

    initial = _spec(leader_model="old-model", leader_skills=None).agents["leader"]
    refreshed = _spec(leader_model="new-model", leader_skills=None).agents["leader"]
    harness = harness_module.TeamHarness(
        initial, None, None, role=TeamRole.LEADER, member_name=None
    )
    harness._make_child_session = lambda team_session: SimpleNamespace(
        pre_run=AsyncMock(), post_run=AsyncMock()
    )
    harness.refresh_agent_spec(refreshed)

    result = asyncio.run(harness.run_once("go"))

    # The rebuild blueprint is a merged copy: fresh model credentials from the
    # tip, everything else still derived from the setup-time spec.
    assert result["ok"] is True
    assert result["spec"] is not refreshed
    assert result["spec"].model is refreshed.model

