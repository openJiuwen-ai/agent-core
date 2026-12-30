# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Round boundaries and scope checks for the completed team snapshot."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from openjiuwen.agent_teams.extensions import completion as api


def _ops():
    return SimpleNamespace(session_context=SimpleNamespace(session_id="s"), package_metadata=object())


@pytest.mark.asyncio
async def test_trajectory_is_scoped_detached_and_paged():
    event = api.TeamCompletedInput("t", "s", "r", "completed", True, "snap")
    records = tuple(api.TeamTrajectoryItem(
        "r", name, name, "leader" if name == "l" else "member", n, {"content": name},
    ) for n, name in enumerate(["l", "a", "b", "l", "a", "b"]))
    owner = _ops()
    state = api.TeamSnapshot(event, records, lambda ops, _: {"a", "l"} if ops is owner else set())
    token = api._SNAPSHOT.set(state)
    try:
        page = await api.trajectory(owner, snapshot_id="snap", limit=2)
        assert [r.member_name for r in page.items] == ["l", "a"]
        page.items[0].message["content"] = "other"
        assert records[0].message["content"] == "l"
        tail = await api.trajectory(owner, snapshot_id="snap", cursor=page.next_cursor)
        assert [r.sequence for r in tail.items] == [3, 4]
        assert tail.next_cursor is None
        sub = await api.trajectory(owner, snapshot_id="snap", team_role="member", member_name="a")
        assert [r.sequence for r in sub.items] == [1, 4]
        with pytest.raises(ValueError):
            await api.trajectory(owner, snapshot_id="snap", team_role="leader", cursor=page.next_cursor)
        for key in ["team_name", "session_id", "round_id", "member_name"]:
            with pytest.raises(PermissionError):
                await api.trajectory(owner, snapshot_id="snap", **{key: "b"})
        with pytest.raises(PermissionError):
            await api.trajectory(_ops(), snapshot_id="snap")
        with pytest.raises(PermissionError):
            await api.trajectory(owner, snapshot_id="other")
        owner.session_context.session_id = "other"
        with pytest.raises(PermissionError):
            await api.trajectory(owner, snapshot_id="snap")
        owner.session_context.session_id = "s"
        owner.package_metadata = None
        with pytest.raises(PermissionError):
            await api.trajectory(owner, snapshot_id="snap")
        owner.package_metadata = object()
        state.expires = 0
        with pytest.raises(PermissionError):
            await api.trajectory(owner, snapshot_id="snap")
    finally:
        api._SNAPSHOT.reset(token)
    with pytest.raises(PermissionError):
        await api.trajectory(owner, snapshot_id="snap")


@pytest.mark.asyncio
@pytest.mark.parametrize("statuses, accepted", [
    ([], False), (["completed", "cancelled"], False), (["in_review"], False),
    (["in_progress"], False), (["completed", "completed"], True),
])
async def test_publish_is_once_and_does_not_wait_for_handlers(statuses, accepted):
    backend = object()
    callback = AsyncMock()
    capture = api.TeamCapture(SimpleNamespace(trigger=callback), "s", "t", None, "r")
    api._ACTIVE[id(backend)] = capture
    try:
        tasks = [(capture.started_ms - 1, "completed")] + [(capture.started_ms, s) for s in statuses]
        for _ in range(2):
            api.publish_completed(backend, SimpleNamespace(task_outcomes=tasks))
        callback.assert_not_awaited()
        await asyncio.gather(*api._PENDING)
        callback.assert_awaited_once()
        assert callback.await_args.args[0].event_input.accepted is accepted
    finally:
        api._ACTIVE.pop(id(backend))


def test_parallel_subjects_reusing_call_ids_and_incomplete_member():
    from openjiuwen.agent_evolving.trajectory.model import TRAJECTORY_ID, Trajectory
    from openjiuwen.agent_evolving.trajectory.spans import attributes_from_map, write_llm_exchange
    from openjiuwen.extensions.observability import semconv as sc

    spans = []
    for index, name in enumerate(["lead", "left", "right", "partial"]):
        identity = {
            sc.OJ_EXECUTION_SUBJECT_ID: f"team-member:s:t:{name}",
            sc.OJ_EXECUTION_SUBJECT_KIND: "team_leader" if index == 0 else "team_member",
        }
        call = {"id": "same", "function": {"name": "read", "arguments": "{}"}}
        exchange = write_llm_exchange(
            [{"role": "user", "content": name}],
            [{"role": "assistant", "tool_calls": [call]}],
        )
        spans.append({
            "traceId": "trace", "spanId": name, "name": "llm.call",
            "startTimeUnixNano": str(index + 1), "endTimeUnixNano": str(index + 2),
            "attributes": attributes_from_map(identity | exchange),
        })
        if name == "partial":
            continue
        spans.append({
            "traceId": "trace", "spanId": name + "-result", "name": "execute_tool read",
            "startTimeUnixNano": str(20 - index), "endTimeUnixNano": str(21 - index),
            "attributes": attributes_from_map(identity | {
                sc.GEN_AI_OPERATION_NAME: "execute_tool",
                sc.GEN_AI_TOOL_NAME: "read", sc.GEN_AI_TOOL_CALL_ID: "same",
                sc.GEN_AI_TOOL_CALL_RESULT: {"success": True, "data": {"content": name}},
            }),
        })
    tr = Trajectory.from_otlp({"resourceSpans": [{
        "resource": {"attributes": attributes_from_map({TRAJECTORY_ID: "id"})},
        "scopeSpans": [{"spans": spans}],
    }]})
    access = SimpleNamespace(filter_messages=lambda name, role, messages: messages)
    rows = api.project_records(tr, api.TeamCapture(None, "s", "t", access, "r"))
    assert [row.sequence for row in rows] == list(range(9))
    results = [
        (row.member_name, json.loads(row.message["content"])["data"]["content"])
        for row in rows if row.message["role"] == "tool"
    ]
    assert results == [
        ("right", "right"), ("left", "left"), ("lead", "lead"),
    ]


@pytest.mark.asyncio
async def test_team_registration_binds_exact_runtime_even_if_another_member_was_last():
    from openjiuwen.core.events import OPS_BUILD_EVENT_TYPE, Event, ExtensionEventBus, SessionContext
    from openjiuwen.core.events.builtins.event_types.tool_register import ToolRegisterSpec
    from openjiuwen.core.foundation.tool import LocalFunction, ToolCard
    from openjiuwen.core.runner import Runner
    from openjiuwen.core.single_agent.agent_runtime import get_agent_runtime
    from openjiuwen.core.single_agent.schema.agent_card import AgentCard
    from openjiuwen.harness.deep_agent import DeepAgent
    from openjiuwen.harness.schema.config import DeepAgentConfig

    sid = "team-registration"
    actors = []
    cards = {}
    runtime = get_agent_runtime()
    for name in ("leader", "analyst", "checker"):
        agent = DeepAgent(AgentCard(id=name, name=name, description=name)).configure(
            DeepAgentConfig(enable_task_loop=False),
        )
        runtime.bind(sid, agent)
        actors.append(agent)

    async def consult() -> str:
        return "read only"

    await Runner.start()
    try:
        builder = await ExtensionEventBus().trigger(Event(OPS_BUILD_EVENT_TYPE, None))
        for agent in actors:
            name = agent.card.id
            ops = builder.build(session_context=SessionContext(sid, agent_id=name))
            tool = LocalFunction(
                card=ToolCard(id="consult-" + name, name="ttse_consult", description="consult"),
                func=consult,
            )
            await ops.tool.register(ToolRegisterSpec(source=tool))
            cards[name] = tool.card
            assert agent.ability_manager.get("ttse_consult") is tool.card
        for agent in actors:
            assert agent.ability_manager.get("ttse_consult") is cards[agent.card.id]
    finally:
        for agent in actors:
            if agent.ability_manager.get("ttse_consult"):
                agent.ability_manager.remove_ability("ttse_consult")
            runtime.unbind(sid, agent)
        await Runner.stop()
