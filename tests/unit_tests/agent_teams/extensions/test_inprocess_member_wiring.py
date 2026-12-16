# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""The full seeding chain: manager → spec extras → derive → rail factories.

Covers the leader assembly end to end (the contract test for the wiring)
and the inprocess teammate channel: ``inprocess_spawn`` configures the
teammate with the leader's very spec object, so the bus seeded into
``spec.build_context.extras`` reaches the teammate's rail factories through
the same per-member derive.
"""

from __future__ import annotations

from typing import Any

import pytest

from openjiuwen.agent_teams.extensions.events import register_team_event_types
from openjiuwen.agent_teams.paths import configure_openjiuwen_home, reset_openjiuwen_home
from openjiuwen.agent_teams.rails.team_context import (
    TeamHandleKey,
    get_extension_bus,
)
from openjiuwen.agent_teams.rails.team_policy_rail import TeamPolicyRail
from openjiuwen.agent_teams.runtime.manager import TeamRuntimeManager
from openjiuwen.agent_teams.schema.blueprint import DeepAgentSpec, TeamAgentSpec
from openjiuwen.core.events import Event, ExtensionEventBus
from openjiuwen.core.events.types import OPS_BUILD_EVENT_TYPE
from openjiuwen.harness.schema.build_context import BuildContext


async def _ready_bus() -> ExtensionEventBus:
    """Create a host-initialized bus with the team events registered."""
    bus = ExtensionEventBus()
    register_team_event_types(bus)
    await bus.trigger(Event(OPS_BUILD_EVENT_TYPE, None))
    return bus


def _seeded_spec(bus: ExtensionEventBus) -> TeamAgentSpec:
    """Build a minimal spec the way the manager seeds it before building.

    Hosts hand the spec its BuildContext (the manager seeds the bus into
    ``build_context.extras``); the default spec has none and stays unwired.
    """
    spec = TeamAgentSpec(
        agents={"leader": DeepAgentSpec()},
        team_name="research-team",
        build_context=BuildContext(language="cn"),
    )
    manager = TeamRuntimeManager()
    manager.set_extension_bus(bus)
    manager._inject_extension_bus(spec)
    return spec


def _policy_rails(harness: Any) -> list[TeamPolicyRail]:
    """Collect TeamPolicyRail instances from the harness's rail queues."""
    native = harness._native
    return [rail for rail in (*native._pending_rails, *native._registered_rails) if isinstance(rail, TeamPolicyRail)]


@pytest.fixture
def isolated_team_home(tmp_path):
    configure_openjiuwen_home(tmp_path / "openjiuwen")
    try:
        yield
    finally:
        reset_openjiuwen_home()


@pytest.mark.usefixtures("isolated_team_home")
@pytest.mark.asyncio
async def test_leader_spec_build_reaches_the_policy_rail() -> None:
    """Manager seeding → spec.build() → the leader's rail defers its build."""
    bus = await _ready_bus()
    spec = _seeded_spec(bus)
    agent = spec.build()

    rails = _policy_rails(agent.harness)
    assert len(rails) == 1
    rail = rails[0]
    assert rail._extension_bus is bus
    # Bus-wired rail: sections deferred to the first model call.
    assert rail._static_sections == []
    assert rail._policy_sections_ready is False
    # The build target the rail kept matches the team it was seeded for.
    assert rail._policy_build_input.team_name == "research-team"


@pytest.mark.usefixtures("isolated_team_home")
@pytest.mark.asyncio
async def test_team_prompt_wiring_survives_inner_react_agent_replacement() -> None:
    bus = await _ready_bus()
    spec = _seeded_spec(bus)
    agent = spec.build()
    native = agent.harness._native

    native.set_react_agent(native._create_react_agent())

    inner = native.react_agent
    assert inner.prompt_builder is native.system_prompt_builder
    assert inner.prompt_attachment_manager is native.prompt_attachment_manager
    assert inner._usage_build_context is native.build_context
    assert inner._usage_agent_id == native.card.id


@pytest.mark.asyncio
async def test_derive_carries_the_bus_to_inprocess_teammates() -> None:
    """inprocess_spawn configures the teammate with the leader's spec — the
    bus rides into the member factories through the per-member derive."""
    bus = await _ready_bus()
    spec = _seeded_spec(bus)
    assert spec.build_context is not None
    assert spec.build_context.extras[TeamHandleKey.EXTENSION_BUS] is bus

    # What the configurator does per member: derive + decoupled extras copy.
    member_context = spec.build_context.derive(
        member_name="researcher",
        role="teammate",
    )
    member_context.extras = dict(member_context.extras)
    assert get_extension_bus(member_context) is bus

    # And what the rail factory then sees for that member.
    from openjiuwen.agent_teams.rails.elements import build_team_policy_rail

    rail = build_team_policy_rail(
        {"member_name": "researcher", "role": "teammate", "language": "cn"},
        member_context,
    )
    assert rail._extension_bus is bus
    assert rail._static_sections == []


@pytest.mark.usefixtures("isolated_team_home")
@pytest.mark.asyncio
async def test_unseeded_spec_builds_the_rail_locally() -> None:
    """Without a bus the same chain builds the sections at construction."""
    spec = TeamAgentSpec(agents={"leader": DeepAgentSpec()}, team_name="research-team")
    agent = spec.build()

    rails = _policy_rails(agent.harness)
    assert len(rails) == 1
    rail = rails[0]
    assert rail._extension_bus is None
    assert rail._static_sections != []
    assert rail._policy_sections_ready is True


# ---------------------------------------------------------------------------
# Host-facing wiring points: the Runner facade and the database resolver
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_runner_facade_injects_the_bus() -> None:
    """Runner.set_team_extension_bus reaches the manager's holders."""
    from openjiuwen.core.runner.runner import GLOBAL_RUNNER
    from openjiuwen.core.runner.team_runner import _TeamRunnerClassMixin

    assert hasattr(_TeamRunnerClassMixin, "set_team_extension_bus")
    manager = GLOBAL_RUNNER._get_team_runtime_manager()
    assert manager.extension_bus is None

    from openjiuwen.core.runner import Runner

    bus = await _ready_bus()
    Runner.set_team_extension_bus(bus)
    assert manager.extension_bus is bus
    Runner.set_team_extension_bus(None)
    assert manager.extension_bus is None


@pytest.mark.asyncio
async def test_database_resolver_resolves_from_the_factory() -> None:
    """The resolver calls the db factory at resolve time and answers from rows."""
    from openjiuwen.agent_teams.context import reset_session_id, set_session_id
    from openjiuwen.agent_teams.extensions.resolver import (
        BackendTeamReadView,
        DatabaseResolver,
    )
    from openjiuwen.agent_teams.tools.database import TeamDatabase
    from openjiuwen.agent_teams.tools.database.config import DatabaseConfig

    token = set_session_id("session-1")
    try:
        database = TeamDatabase(DatabaseConfig(connection_string=":memory:"))
        await database.initialize()
        await database.team.create_team("research-team", "Research", "leader")
    finally:
        reset_session_id(token)

    async def factory() -> TeamDatabase:
        return database

    try:
        resolver = DatabaseResolver(factory)
        view = await resolver.resolve("session-1", "research-team")
        assert isinstance(view, BackendTeamReadView)
        # The session id selects dynamic tables, not access: a team with
        # rows answers from any session that knows its name.
        assert await resolver.resolve("other-session", "research-team") is not None
        assert await resolver.resolve("session-1", "other-team") is None
        assert await resolver.resolve(None, "research-team") is None
    finally:
        await database.close()


@pytest.mark.usefixtures("isolated_team_home")
@pytest.mark.asyncio
async def test_provider_preparation_runs_on_each_leader_and_teammate_view(monkeypatch):
    from openjiuwen.agent_teams.agent.team_agent import TeamAgent
    from openjiuwen.agent_teams.runtime.metadata import write_team_namespace
    from openjiuwen.agent_teams.schema.team import TeamRole, TeamRuntimeContext, TeamSpec
    from openjiuwen.agent_teams.spawn.inprocess_spawn import inprocess_spawn
    from openjiuwen.core.runner.runner import Runner
    from openjiuwen.core.session.agent_team import create_agent_team_session

    views = []

    class HostContext(BuildContext):
        async def prepare_member_providers(self, spec):
            assert self.workspace is not None
            assert "_parent_model" in self.extras
            views.append(self)

    async def run_member(agent, inputs, **kwargs):
        assert views[-1].member_name == agent.member_name

    monkeypatch.setattr(Runner, "run_agent_team", run_member)
    spec = TeamAgentSpec(
        agents={"leader": DeepAgentSpec(), "teammate": DeepAgentSpec()},
        team_name="research-team", build_context=HostContext(),
    )
    leader = await TeamRuntimeManager._build_leader(spec, None)
    team = TeamSpec(team_name=spec.team_name, display_name=spec.team_name, leader_member_name=leader.member_name)
    member = TeamRuntimeContext(role=TeamRole.TEAMMATE, member_name="researcher", team_spec=team)
    for _ in range(2):
        handle = await inprocess_spawn(leader, member)
        await handle._task
    session = create_agent_team_session(session_id="recovered-team", team_id=spec.team_name)
    context = TeamRuntimeContext(role=TeamRole.LEADER, member_name=leader.member_name, team_spec=team)
    write_team_namespace(session, spec.team_name, {"spec": spec.model_dump(), "context": context.model_dump()})
    recovered = await TeamAgent.recover_from_session_async(session, spec.team_name, spec)
    assert recovered.session_id == "recovered-team"
    assert [view.member_name for view in views] == [leader.member_name, "researcher", "researcher", leader.member_name]
    assert len({id(view) for view in views}) == 4
    assert all(view is not spec.build_context for view in views)


@pytest.mark.usefixtures("isolated_team_home")
@pytest.mark.asyncio
async def test_host_discovery_sees_initial_member_grants(monkeypatch):
    import asyncio
    from pathlib import Path

    from openjiuwen.agent_teams.rails import team_skill_use_rail
    from openjiuwen.agent_teams.skill.visibility import SCOPE_MEMBER, read_skill_visibility
    from openjiuwen.harness.schema.deep_agent_spec import RailSpec

    calls = []
    bootstrap = team_skill_use_rail.bootstrap_skill_visibility

    def seed(*args, **kwargs):
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()
        calls.append(args[0])
        return bootstrap(*args, **kwargs)

    class HostContext(BuildContext):
        async def prepare_member_providers(self, spec):
            grant = next(item for item in spec.rails if item.type == "core.team.skill_use")
            path = Path(grant.params["member_visibility_path"])
            assert read_skill_visibility(path, scope=SCOPE_MEMBER, entity_id=self.member_name).allow == ["alpha"]

    monkeypatch.setattr(team_skill_use_rail, "bootstrap_skill_visibility", seed)
    rail = RailSpec(type="core.team.skill_use", params={"bootstrap_allow": ["alpha"]})
    spec = TeamAgentSpec(
        agents={"leader": DeepAgentSpec(rails=[rail])}, team_name="grant-team", build_context=HostContext(),
    )
    await spec.build_async()
    assert len(calls) == 1
