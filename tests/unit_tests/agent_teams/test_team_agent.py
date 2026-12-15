# coding: utf-8
"""Tests for TeamAgent configuration and spawn payloads."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock

import pytest

from openjiuwen.agent_teams.interaction.payload import HumanAgentMessage
from openjiuwen.agent_teams.agent.team_agent import TeamAgent
from openjiuwen.agent_teams.prompts import TeamSectionName
from openjiuwen.agent_teams.rails import TeamPlanModeRail, TeamPolicyRail
from openjiuwen.agent_teams.schema.blueprint import (
    DeepAgentSpec,
    TeamAgentSpec,
    TransportSpec,
)
from openjiuwen.agent_teams.schema.team import (
    TeamMemberSpec,
    TeamRole,
    TeamRuntimeContext,
    TeamSpec,
)
from openjiuwen.core.runner.spawn import SpawnAgentKind
from openjiuwen.core.single_agent.schema.agent_card import AgentCard


def _dummy_agents(**overrides) -> dict[str, DeepAgentSpec]:
    """Build a minimal agents dict for unit tests (no real LLM)."""
    defaults = dict(overrides)
    return {"leader": DeepAgentSpec(**defaults)}


class _FakeCoordination:
    """Minimal coordination double for TeamAgent invoke branch tests."""

    def __init__(self, agent: TeamAgent) -> None:
        self._agent = agent
        self.started = False
        self.finalized = False
        self.enqueued_inputs: list[Any] = []
        self.mailbox_enqueued = False
        self.task_poll_enqueued = False

    async def start(self, session=None) -> None:
        self.started = True

    async def enqueue_user_input(self, inputs: Any) -> None:
        self.enqueued_inputs.append(inputs)
        await self._agent._stream_controller.stream_queue.put(None)

    async def enqueue_initial_mailbox_poll(self) -> None:
        self.mailbox_enqueued = True

    async def enqueue_initial_task_poll(self) -> None:
        self.task_poll_enqueued = True

    async def finalize_round(self) -> None:
        self.finalized = True


@pytest.mark.level0
def test_team_agent_leader_policy() -> None:
    leader = TeamAgentSpec(
        agents=_dummy_agents(),
        team_name="delivery",
    ).build()

    assert leader.role == TeamRole.LEADER
    # TeamLeader identity is injected by TeamPolicyRail as a PromptSection
    # before each model call, not stored in deep_config.system_prompt
    # (which stays None). Since F_76 the leader's only prefix section is the
    # bootstrap — the collaboration policy is disclosed by build_team.
    policy_rail = next(
        r for r in leader.harness.inner_agent._pending_rails if isinstance(r, TeamPolicyRail)
    )
    bootstrap_section = next(
        s for s in policy_rail._static_sections if s.name == TeamSectionName.BOOTSTRAP
    )
    assert "TeamLeader" in bootstrap_section.render("cn")
    assert "build_team" in bootstrap_section.render("cn")


@pytest.mark.level0
def test_team_plan_leader_mounts_team_plan_mode_rail() -> None:
    leader = TeamAgentSpec(
        agents=_dummy_agents(),
        team_name="delivery",
        enable_team_plan=True,
    ).build()

    assert leader.harness.find_rails(TeamPlanModeRail)


@pytest.mark.level0
def test_team_normal_leader_does_not_mount_team_plan_mode_rail() -> None:
    leader = TeamAgentSpec(
        agents=_dummy_agents(),
        team_name="delivery",
        enable_team_plan=False,
    ).build()

    assert not leader.harness.find_rails(TeamPlanModeRail)


@pytest.mark.level0
def test_spawn_payload_contains_member_identity() -> None:
    leader = TeamAgentSpec(
        agents=_dummy_agents(),
        team_name="delivery",
        transport=TransportSpec(type="pyzmq", params={
            "team_id": "delivery-team",
            "node_id": "leader",
            "direct_addr": "tcp://127.0.0.1:19001",
            "pubsub_publish_addr": "tcp://127.0.0.1:19100",
            "pubsub_subscribe_addr": "tcp://127.0.0.1:19101",
        }),
    ).build()
    ctx = leader.build_member_context(TeamMemberSpec(
        member_name="fe-1",
        display_name="Frontend Expert",
        role_type=TeamRole.TEAMMATE,
        desc="追求交互质量的前端工程师",
    ))

    payload = leader.build_spawn_payload(
        ctx,
        initial_message="Review the design system impact.",
    )

    assert payload["coordination"]["role"] == "teammate"
    assert payload["coordination"]["desc"] == "追求交互质量的前端工程师"
    assert payload["coordination"]["transport"]["node_id"] == "fe-1"
    assert payload["query"] == "Review the design system impact."


@pytest.mark.level0
def test_external_transport_is_separate_from_team_transport(monkeypatch) -> None:
    captured_contexts: list[TeamRuntimeContext] = []

    def capture_context(self, _spec, context):
        captured_contexts.append(context)
        return self

    monkeypatch.setattr(TeamAgent, "configure", capture_context)

    TeamAgentSpec(
        agents=_dummy_agents(),
        team_name="delivery",
        transport=TransportSpec(
            type="pyzmq",
            params={
                "team_id": "delivery-team",
                "node_id": "leader",
                "direct_addr": "tcp://127.0.0.1:19001",
                "pubsub_publish_addr": "tcp://127.0.0.1:19100",
                "pubsub_subscribe_addr": "tcp://127.0.0.1:19101",
            },
        ),
        external_transport=TransportSpec(
            type="hybrid",
            params={"external_publish_url": "ws://gateway:19000/ws"},
        ),
    ).build()

    context = captured_contexts[0]
    assert context.messager_config is not None
    assert context.messager_config.backend == "pyzmq"
    external_config = context.team_spec.external_messager_config
    assert external_config is not None
    assert external_config.backend == "hybrid"
    assert external_config.external_publish_url == "ws://gateway:19000/ws"


@pytest.mark.asyncio
@pytest.mark.level1
async def test_spawn_config_contains_serializable_team_agent_payload() -> None:
    leader = TeamAgentSpec(
        agents=_dummy_agents(workspace=None),
        team_name="delivery",
        transport=TransportSpec(type="pyzmq", params={
            "team_id": "delivery-team",
            "node_id": "leader",
            "direct_addr": "tcp://127.0.0.1:19001",
            "pubsub_publish_addr": "tcp://127.0.0.1:19100",
            "pubsub_subscribe_addr": "tcp://127.0.0.1:19101",
        }),
    ).build()
    ctx = leader.build_member_context(TeamMemberSpec(
        member_name="be-1",
        display_name="Backend Expert",
        role_type=TeamRole.TEAMMATE,
        desc="严谨的后端架构师",
    ))

    spawn_config = leader.build_spawn_config(ctx)

    assert spawn_config.agent_kind == SpawnAgentKind.TEAM_AGENT
    assert spawn_config.runner_config is not None
    assert "spec" in spawn_config.payload
    assert "context" in spawn_config.payload
    assert spawn_config.payload["context"]["role"] == "teammate"
    assert spawn_config.payload["context"]["messager_config"]["node_id"] == "be-1"

    json.dumps(spawn_config.model_dump(mode="json"))

    teammate = await TeamAgent.from_spawn_payload(spawn_config.payload)

    assert teammate.role == TeamRole.TEAMMATE
    assert teammate.card.name == "be-1"
    assert teammate.runtime_context is not None
    assert teammate.runtime_context.messager_config is not None
    assert teammate.runtime_context.messager_config.node_id == "be-1"


@pytest.mark.level1
def test_runtime_context_roundtrips_with_pydantic_serialization() -> None:
    context = TeamRuntimeContext(
        role=TeamRole.LEADER,
        member_name="leader-1",
        desc="pm",
        team_spec=TeamSpec(team_name="demo", display_name="demo"),
    )

    restored = TeamRuntimeContext.model_validate(context.model_dump(mode="json"))

    assert restored.role == TeamRole.LEADER
    assert restored.member_name == "leader-1"
    assert restored.desc == "pm"


@pytest.mark.level0
def test_setup_agent_builds_leader_member_handle() -> None:
    """Leader gets a TeamMember handle eagerly during configure().

    Regression guard: the leader's status / execution transitions are
    silent no-ops unless ``_state.team_member`` is populated. The handle
    must be built for the leader just like for teammates, not deferred
    to a callback path that never fires for a BUSY-registered leader.
    """
    leader = TeamAgentSpec(
        agents=_dummy_agents(),
        team_name="delivery",
    ).build()

    assert leader.role == TeamRole.LEADER
    handle = leader._state.team_member
    assert handle is not None
    assert handle.member_name == leader.member_name


@pytest.mark.asyncio
@pytest.mark.level0
async def test_leader_initial_direct_human_agent_route_skips_leader_user_input() -> None:
    leader = TeamAgentSpec(
        agents=_dummy_agents(),
        team_name="delivery",
        enable_hitt=True,
        predefined_members=[
            TeamMemberSpec(
                member_name="human-counter-1",
                display_name="Human Counter",
                role_type=TeamRole.HUMAN_AGENT,
                desc="human counter",
            ),
            TeamMemberSpec(
                member_name="ai-counter-1",
                display_name="AI Counter",
                role_type=TeamRole.TEAMMATE,
                desc="ai counter",
            ),
        ],
    ).build()
    coordination = _FakeCoordination(leader)
    leader._coordination = coordination

    dispatched: list[list[HumanAgentMessage]] = []

    async def dispatch(payloads: list[HumanAgentMessage]) -> None:
        dispatched.append(payloads)
        await leader._stream_controller.stream_queue.put(None)

    leader._dispatch_initial_leader_route = AsyncMock(side_effect=dispatch)

    await leader.invoke({"query": "$human-counter-1 @ai-counter-1 我报2"})

    leader._dispatch_initial_leader_route.assert_awaited_once()
    assert dispatched == [
        [
            HumanAgentMessage(
                body="我报2",
                sender="human-counter-1",
                target="ai-counter-1",
            ),
        ],
    ]
    assert coordination.enqueued_inputs == []
    assert coordination.mailbox_enqueued is False
    assert coordination.finalized is True


@pytest.mark.asyncio
@pytest.mark.level0
async def test_leader_initial_human_agent_avatar_route_skips_leader_user_input() -> None:
    leader = TeamAgentSpec(
        agents=_dummy_agents(),
        team_name="delivery",
        enable_hitt=True,
        predefined_members=[
            TeamMemberSpec(
                member_name="human-counter-1",
                display_name="Human Counter",
                role_type=TeamRole.HUMAN_AGENT,
                desc="human counter",
            ),
        ],
    ).build()
    coordination = _FakeCoordination(leader)
    leader._coordination = coordination

    dispatched: list[list[HumanAgentMessage]] = []

    async def dispatch(payloads: list[HumanAgentMessage]) -> None:
        dispatched.append(payloads)
        await leader._stream_controller.stream_queue.put(None)

    leader._dispatch_initial_leader_route = AsyncMock(side_effect=dispatch)

    await leader.invoke({"query": "$human-counter-1 我报2"})

    leader._dispatch_initial_leader_route.assert_awaited_once()
    assert dispatched == [[HumanAgentMessage(body="我报2", sender="human-counter-1")]]
    assert coordination.enqueued_inputs == []
    assert coordination.mailbox_enqueued is False
    assert coordination.finalized is True


@pytest.mark.asyncio
@pytest.mark.level0
async def test_leader_initial_direct_human_agent_stream_route_skips_leader_user_input() -> None:
    leader = TeamAgentSpec(
        agents=_dummy_agents(),
        team_name="delivery",
        enable_hitt=True,
        predefined_members=[
            TeamMemberSpec(
                member_name="human-counter-1",
                display_name="Human Counter",
                role_type=TeamRole.HUMAN_AGENT,
                desc="human counter",
            ),
            TeamMemberSpec(
                member_name="ai-counter-1",
                display_name="AI Counter",
                role_type=TeamRole.TEAMMATE,
                desc="ai counter",
            ),
        ],
    ).build()
    coordination = _FakeCoordination(leader)
    leader._coordination = coordination

    dispatched: list[list[HumanAgentMessage]] = []

    async def dispatch(payloads: list[HumanAgentMessage]) -> None:
        dispatched.append(payloads)
        await leader._stream_controller.stream_queue.put(None)

    leader._dispatch_initial_leader_route = AsyncMock(side_effect=dispatch)

    chunks = [chunk async for chunk in leader.stream({"query": "$human-counter-1 @ai-counter-1 我报2"})]

    assert chunks == []
    leader._dispatch_initial_leader_route.assert_awaited_once()
    assert dispatched == [
        [
            HumanAgentMessage(
                body="我报2",
                sender="human-counter-1",
                target="ai-counter-1",
            ),
        ],
    ]
    assert coordination.enqueued_inputs == []
    assert coordination.mailbox_enqueued is False
    assert coordination.finalized is True


@pytest.mark.asyncio
@pytest.mark.level0
async def test_leader_initial_human_agent_avatar_stream_route_skips_leader_user_input() -> None:
    leader = TeamAgentSpec(
        agents=_dummy_agents(),
        team_name="delivery",
        enable_hitt=True,
        predefined_members=[
            TeamMemberSpec(
                member_name="human-counter-1",
                display_name="Human Counter",
                role_type=TeamRole.HUMAN_AGENT,
                desc="human counter",
            ),
        ],
    ).build()
    coordination = _FakeCoordination(leader)
    leader._coordination = coordination

    dispatched: list[list[HumanAgentMessage]] = []

    async def dispatch(payloads: list[HumanAgentMessage]) -> None:
        dispatched.append(payloads)
        await leader._stream_controller.stream_queue.put(None)

    leader._dispatch_initial_leader_route = AsyncMock(side_effect=dispatch)

    chunks = [chunk async for chunk in leader.stream({"query": "$human-counter-1 我报2"})]

    assert chunks == []
    leader._dispatch_initial_leader_route.assert_awaited_once()
    assert dispatched == [[HumanAgentMessage(body="我报2", sender="human-counter-1")]]
    assert coordination.enqueued_inputs == []
    assert coordination.mailbox_enqueued is False
    assert coordination.finalized is True


@pytest.mark.asyncio
@pytest.mark.level0
async def test_teammate_initial_dollar_input_stays_regular_user_input() -> None:
    leader = TeamAgentSpec(
        agents=_dummy_agents(workspace=None),
        team_name="delivery",
    ).build()
    ctx = leader.build_member_context(
        TeamMemberSpec(
            member_name="ai-counter-1",
            display_name="AI Counter",
            role_type=TeamRole.TEAMMATE,
            desc="ai counter",
        )
    )
    spawn_config = leader.build_spawn_config(ctx)
    teammate = await TeamAgent.from_spawn_payload(spawn_config.payload)
    coordination = _FakeCoordination(teammate)
    teammate._coordination = coordination
    teammate._dispatch_initial_leader_route = AsyncMock()

    inputs = {"query": "$human-counter-1 @ai-counter-1 我报2"}
    await teammate.invoke(inputs)

    teammate._dispatch_initial_leader_route.assert_not_awaited()
    assert coordination.enqueued_inputs == [inputs]
    assert coordination.mailbox_enqueued is True
    assert coordination.finalized is True


@pytest.mark.asyncio
@pytest.mark.level0
async def test_inprocess_teammate_initial_dollar_input_stays_regular_user_input() -> None:
    team_spec = TeamSpec(
        team_name="delivery",
        display_name="delivery",
        leader_member_name="leader",
    )
    spec = TeamAgentSpec(
        agents=_dummy_agents(),
        team_name="delivery",
    )
    ctx = TeamRuntimeContext(
        role=TeamRole.TEAMMATE,
        member_name="ai-counter-1",
        desc="ai counter",
        team_spec=team_spec,
    )
    teammate = TeamAgent(AgentCard(id="ai-counter-1", name="ai-counter-1", description="test")).configure(spec, ctx)
    coordination = _FakeCoordination(teammate)
    teammate._coordination = coordination
    teammate._dispatch_initial_leader_route = AsyncMock()

    inputs = {"query": "$human-counter-1 @ai-counter-1 我报2"}
    await teammate.invoke(inputs)

    teammate._dispatch_initial_leader_route.assert_not_awaited()
    assert coordination.enqueued_inputs == [inputs]
    assert coordination.mailbox_enqueued is True
    assert coordination.finalized is True


@pytest.mark.asyncio
@pytest.mark.level0
async def test_inprocess_teammate_initial_dollar_stream_stays_regular_user_input() -> None:
    team_spec = TeamSpec(
        team_name="delivery",
        display_name="delivery",
        leader_member_name="leader",
    )
    spec = TeamAgentSpec(
        agents=_dummy_agents(),
        team_name="delivery",
    )
    ctx = TeamRuntimeContext(
        role=TeamRole.TEAMMATE,
        member_name="ai-counter-1",
        desc="ai counter",
        team_spec=team_spec,
    )
    teammate = TeamAgent(AgentCard(id="ai-counter-1", name="ai-counter-1", description="test")).configure(spec, ctx)
    coordination = _FakeCoordination(teammate)
    teammate._coordination = coordination
    teammate._dispatch_initial_leader_route = AsyncMock()

    inputs = {"query": "$human-counter-1 @ai-counter-1 我报2"}
    chunks = [chunk async for chunk in teammate.stream(inputs)]

    assert chunks == []
    teammate._dispatch_initial_leader_route.assert_not_awaited()
    assert coordination.enqueued_inputs == [inputs]
    assert coordination.mailbox_enqueued is True
    assert coordination.finalized is True


@pytest.mark.asyncio
@pytest.mark.level1
async def test_setup_agent_builds_teammate_member_handle() -> None:
    """Teammate still gets its TeamMember handle from configure() (no regression)."""
    leader = TeamAgentSpec(
        agents=_dummy_agents(workspace=None),
        team_name="delivery",
        transport=TransportSpec(
            type="pyzmq",
            params={
                "team_id": "delivery-team",
                "node_id": "leader",
                "direct_addr": "tcp://127.0.0.1:19002",
                "pubsub_publish_addr": "tcp://127.0.0.1:19102",
                "pubsub_subscribe_addr": "tcp://127.0.0.1:19103",
            },
        ),
    ).build()
    ctx = leader.build_member_context(
        TeamMemberSpec(
            member_name="be-1",
            display_name="Backend Expert",
            role_type=TeamRole.TEAMMATE,
            desc="严谨的后端架构师",
        )
    )
    spawn_config = leader.build_spawn_config(ctx)

    teammate = await TeamAgent.from_spawn_payload(spawn_config.payload)

    assert teammate.role == TeamRole.TEAMMATE
    handle = teammate._state.team_member
    assert handle is not None
    assert handle.member_name == "be-1"


@pytest.mark.asyncio
@pytest.mark.level0
async def test_external_cli_teammate_gets_self_unblocked_listener() -> None:
    """EXTERNAL_CLI members share the self-unblocked notice gate (B_20261215).

    Both coordinated-member roles claim and complete tasks the same way, so
    both live in the TASK_UNBLOCKED self-filter dead zone: an external CLI
    member's TeamAgent runs in-process, and its runtime's ``send`` carries
    the same follow-up semantics as a native teammate's harness. The role
    never appears in ``TeamMemberSpec.role_type`` (spawn tools register the
    DB row directly), so the payload is hand-built the way a recovered
    member's would be.
    """
    spec = TeamAgentSpec(agents=_dummy_agents(), team_name="notice-team")
    ctx = TeamRuntimeContext(
        role=TeamRole.EXTERNAL_CLI,
        member_name="cli-1",
        display_name="CLI Member",
        desc="external cli member",
        team_spec=TeamSpec(team_name="notice-team", display_name="notice"),
    )
    payload = {"spec": spec.model_dump(mode="json"), "context": ctx.model_dump(mode="json")}

    teammate = await TeamAgent.from_spawn_payload(payload)

    assert teammate.role == TeamRole.EXTERNAL_CLI
    assert teammate.task_manager is not None
    assert teammate.task_manager._self_unblocked_listener is not None


@pytest.mark.asyncio
@pytest.mark.level1
async def test_self_unblocked_listener_gate_excludes_leader_and_scheduled() -> None:
    """Leaders never carry the notice; scheduled dispatch keeps the scheduler channel."""
    leader = TeamAgentSpec(agents=_dummy_agents(), team_name="notice-team").build()
    assert leader.task_manager is not None
    assert leader.task_manager._self_unblocked_listener is None

    scheduled_leader = TeamAgentSpec(
        agents=_dummy_agents(),
        team_name="notice-team-sched",
        dispatch_mode="scheduled",
    ).build()
    ctx = scheduled_leader.build_member_context(
        TeamMemberSpec(
            member_name="dev-1",
            display_name="Dev",
            role_type=TeamRole.TEAMMATE,
            desc="dev",
        )
    )

    spawn_config = scheduled_leader.build_spawn_config(ctx)
    teammate = await TeamAgent.from_spawn_payload(spawn_config.payload)

    assert teammate.role == TeamRole.TEAMMATE
    assert teammate.task_manager is not None
    assert teammate.task_manager._self_unblocked_listener is None


@pytest.mark.asyncio
@pytest.mark.level1
async def test_self_unblocked_listener_delivers_wrapped_follow_up(monkeypatch) -> None:
    """The injected listener delivers a task-unblocked event as a follow-up.

    Guards the wiring the manager-layer tests cannot see: the closure wraps
    the rendered body in a ``<team-event kind="task-unblocked">`` block and
    rides ``deliver_input(use_steer=False)`` so the notice queues behind the
    closing round instead of interrupting it. A regression in either half
    (steer flip or unwrapped body) would not surface anywhere else.
    """
    from types import SimpleNamespace

    spec = TeamAgentSpec(agents=_dummy_agents(), team_name="notice-team")
    ctx = TeamRuntimeContext(
        role=TeamRole.TEAMMATE,
        member_name="dev-1",
        display_name="Dev",
        desc="dev",
        team_spec=TeamSpec(team_name="notice-team", display_name="notice"),
    )
    payload = {"spec": spec.model_dump(mode="json"), "context": ctx.model_dump(mode="json")}
    teammate = await TeamAgent.from_spawn_payload(payload)

    listener = teammate.task_manager._self_unblocked_listener
    assert listener is not None

    delivered: list[tuple[Any, bool]] = []

    async def record_deliver(content: Any, *, use_steer: bool = True, run_context: Any = None) -> None:
        delivered.append((content, use_steer))

    monkeypatch.setattr(teammate, "deliver_input", record_deliver)

    await listener([SimpleNamespace(task_id="down", title="collect")])

    assert len(delivered) == 1
    content, use_steer = delivered[0]
    assert use_steer is False
    assert '<team-event kind="task-unblocked">' in content
    assert "- down · collect" in content
