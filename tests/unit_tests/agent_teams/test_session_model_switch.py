# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Switching a team's session model while the team is stopped or paused.

The session model is the model the request selects for the leader. A team
that was built on another model must run on the requested one after it is
rebuilt, and members that followed the old model must follow the new one.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
import uuid

import pytest

from openjiuwen.agent_teams.agent.coordination.kernel import CoordinationKernel
from openjiuwen.agent_teams.agent.team_agent import (
    TeamAgent,
    agent_model,
    requested_session_model_name,
)
from openjiuwen.agent_teams.context import reset_session_id, set_session_id
from openjiuwen.agent_teams.models.pool import ModelPoolEntry
from openjiuwen.agent_teams.runtime import manager as manager_module
from openjiuwen.agent_teams.runtime.dispatch import RunActionKind
from openjiuwen.agent_teams.runtime.manager import ModelSwitchResult, TeamRuntimeManager, _session_model_identity
from openjiuwen.agent_teams.runtime.metadata import (
    merge_pending_model_remap,
    read_pending_model_remap,
    read_team_namespace,
    write_team_namespace,
)
from openjiuwen.agent_teams.runtime.pool import ActiveTeam, RuntimeState
from openjiuwen.agent_teams.schema.blueprint import TeamAgentSpec
from openjiuwen.agent_teams.schema.team import TeamRuntimeContext
from openjiuwen.agent_teams.tools.database import DatabaseConfig, TeamDatabase
from openjiuwen.agent_teams.tools.database.engine import DatabaseType
from openjiuwen.agent_teams.tools.member_options import clear_member_model_ref_for_model, get_member_model_ref
from openjiuwen.core.session.agent_team import create_agent_team_session
from openjiuwen.core.single_agent import AgentCard
from openjiuwen.harness.schema.deep_agent_spec import TeamModelConfig

pytestmark = pytest.mark.level1

TEAM = "switch_team"


def _model(name: str, endpoint: str = "http://models.invalid/v1") -> dict:
    """A serialisable model configuration naming ``name``."""
    return {
        "model_client_config": {
            "client_provider": "OpenAI",
            "api_key": "test-key",
            "api_base": endpoint,
            "model_name": name,
        },
        "model_request_config": {"model": name},
    }


def _checkpoint(model: dict) -> None:
    """Persist a leader that was built on ``model``."""
    session = create_agent_team_session(session_id=f"switch_{uuid.uuid4().hex}", team_id=TEAM)
    write_team_namespace(
        session,
        TEAM,
        {
            "spec": {
                "team_name": TEAM,
                "agents": {
                    "leader": {"model": model},
                    "teammate": {"model": model},
                    "reviewer": {"model": _model("model-c")},
                },
            },
            "context": {
                "role": "leader",
                "member_name": "leader",
                "desc": "leader",
                "team_spec": {
                    "team_name": TEAM,
                    "display_name": TEAM,
                    "leader_member_name": "leader",
                },
                "messager_config": {},
                "db_config": {},
                "member_model": model,
            },
        },
    )
    return session


def _request(model: dict | None) -> TeamAgentSpec:
    """The spec assembled for a request that selected ``model``."""
    agents = {} if model is None else {"leader": {"model": model}, "teammate": {"model": model}}
    return TeamAgentSpec.model_validate(
        {
            "team_name": TEAM,
            "agents": agents,
            "model_pool_strategy": "by_model_name",
            "model_pool": [
                ModelPoolEntry(
                    model_name=name,
                    api_key="test-key",
                    api_base_url="http://models.invalid/v1",
                    api_provider="OpenAI",
                ).model_dump(mode="json")
                for name in ("model-b", "model-a")
            ],
        }
    )


def _name(model) -> str | None:
    return _session_model_identity(model)[0] if model is not None else None


def test_requested_session_model_name_reads_the_leader_model():
    assert requested_session_model_name(_request(_model("model-b"))) == "model-b"
    assert requested_session_model_name(_request(None)) is None
    # A model group names no single model; recovery keeps its existing behaviour.
    assert requested_session_model_name(_request(_model("*"))) is None


def test_session_model_identity_includes_the_endpoint():
    assert _session_model_identity(None) is None
    first = _request(_model("model-a")).agents["leader"].model
    same_endpoint = _request(_model("model-a")).agents["leader"].model
    other_endpoint = _request(_model("model-a", "http://other.invalid/v1")).agents["leader"].model
    assert _session_model_identity(first) == _session_model_identity(same_endpoint)
    assert _session_model_identity(first) != _session_model_identity(other_endpoint)


@pytest.mark.asyncio
async def test_rebuilt_leader_follows_the_requested_model_and_marks_the_old_one():
    session = _checkpoint(_model("model-a"))

    agent = TeamAgent.recover_from_session(session, TEAM, runtime_spec=_request(_model("model-b")))

    assert _name(agent.runtime_context.member_model) == "model-b"
    assert _name(agent.spec.agents["leader"].model) == "model-b"
    # Roles that followed the old session model follow the new one.
    assert _name(agent.spec.agents["teammate"].model) == "model-b"
    # A role on a model of its own is left alone.
    assert _name(agent.spec.agents["reviewer"].model) == "model-c"
    assert read_pending_model_remap(session, TEAM) == "model-a"


@pytest.mark.asyncio
async def test_rebuilt_leader_keeps_the_checkpoint_when_the_model_did_not_change():
    session = _checkpoint(_model("model-a"))

    agent = TeamAgent.recover_from_session(session, TEAM, runtime_spec=_request(_model("model-a")))

    assert _name(agent.runtime_context.member_model) == "model-a"
    assert _name(agent.spec.agents["teammate"].model) == "model-a"
    assert read_pending_model_remap(session, TEAM) is None


@pytest.mark.asyncio
async def test_rebuilt_leader_keeps_the_checkpoint_when_the_request_names_no_model():
    session = _checkpoint(_model("model-a"))

    agent = TeamAgent.recover_from_session(session, TEAM, runtime_spec=_request(None))

    assert _name(agent.runtime_context.member_model) == "model-a"
    assert read_pending_model_remap(session, TEAM) is None


@pytest.mark.asyncio
async def test_rebuilt_leader_without_an_allocated_model_follows_the_requested_model():
    """A leader may run on its role's model instead of an allocated one."""
    session = create_agent_team_session(session_id=f"switch_role_{uuid.uuid4().hex}", team_id=TEAM)
    context = _checkpoint(_model("model-a"))
    # Read the checkpoint written by the helper and drop the allocated model.
    write_team_namespace(
        session,
        TEAM,
        {
            "spec": read_team_namespace(context, TEAM)["spec"],
            "context": {key: value for key, value in read_team_namespace(context, TEAM)["context"].items()
                        if key != "member_model"},
        },
    )

    agent = TeamAgent.recover_from_session(session, TEAM, runtime_spec=_request(_model("model-b")))

    assert _name(agent_model(agent)) == "model-b"
    assert _name(agent.spec.agents["teammate"].model) == "model-b"
    assert _name(agent.spec.agents["reviewer"].model) == "model-c"
    assert read_pending_model_remap(session, TEAM) == "model-a"


@pytest.mark.asyncio
async def test_rebuilt_leader_follows_the_requested_model_on_another_endpoint():
    """The same model name on another endpoint is another model."""
    session = _checkpoint(_model("model-a"))
    requested = _model("model-a", "http://other.invalid/v1")

    agent = TeamAgent.recover_from_session(session, TEAM, runtime_spec=_request(requested))

    expected = _session_model_identity(TeamModelConfig.model_validate(requested))
    assert _session_model_identity(agent.runtime_context.member_model) == expected
    assert _session_model_identity(agent.spec.agents["teammate"].model) == expected
    assert read_pending_model_remap(session, TEAM) == "model-a"


def test_agent_model_falls_back_to_the_model_of_the_role():
    """An agent whose harness and context name no model runs on its role's model."""
    agent = SimpleNamespace(
        harness=SimpleNamespace(agent_spec=SimpleNamespace(model=None)),
        runtime_context=SimpleNamespace(member_model=None),
        role="leader",
        spec=_request(_model("model-a")),
    )

    assert _name(agent_model(agent)) == "model-a"

    agent.spec = _request(None)
    assert agent_model(agent) is None


def _paused_manager(built_on: dict | None, request: TeamAgentSpec):
    """A manager whose pool holds a paused leader built on ``built_on``.

    The paused team has the same model pool as ``request``, so that only the
    session model can differ between them.
    """
    context = TeamRuntimeContext.model_validate(
        {
            "role": "leader",
            "member_name": "leader",
            "team_spec": {
                "team_name": TEAM,
                "display_name": TEAM,
                "model_pool": [entry.model_dump(mode="json") for entry in request.model_pool],
                "model_pool_strategy": request.model_pool_strategy,
            },
            "member_model": built_on,
        }
    )
    agent = SimpleNamespace(
        runtime_context=SimpleNamespace(team_spec=context.team_spec, member_model=context.member_model),
        member_name="leader",
    )
    manager = TeamRuntimeManager()
    # A rebuilt leader is not torn down for real in this test; only the decision matters.
    manager.stop_team = AsyncMock()
    return manager, agent


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("requested", "rebuilt"),
    [
        (_model("model-a"), False),
        (_model("model-a", "http://other.invalid/v1"), True),
        (_model("model-b"), True),
        (None, False),
    ],
    ids=["same-model", "same-name-other-endpoint", "other-model", "no-model-in-request"],
)
async def test_paused_leader_is_rebuilt_only_when_the_requested_model_differs(requested, rebuilt):
    request = _request(requested)
    manager, agent = _paused_manager(_model("model-a"), request)
    await manager.pool.add(
        ActiveTeam(
            team_name=TEAM,
            agent=agent,
            current_session_id="paused-session",
            state=RuntimeState.PAUSED,
        )
    )

    # Only the dispatch decision is of interest here; applying it is stubbed out.
    with (
        patch.object(
            TeamRuntimeManager,
            "_inspect_session",
            AsyncMock(return_value=(True, True, "created")),
        ),
        patch.object(
            TeamRuntimeManager, "_apply_action", AsyncMock(return_value=SimpleNamespace(agent=None))
        ) as apply_action,
    ):
        await manager.activate(request, "paused-session", None)

    expected = RunActionKind.COLD_RECOVER if rebuilt else RunActionKind.RESUME_FROM_PAUSE
    assert apply_action.await_args.args[0].kind is expected
    assert manager.stop_team.await_count == (1 if rebuilt else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("rebuilt", [True, False], ids=["other-model", "same-model"])
async def test_paused_leader_on_its_role_model_is_rebuilt_only_for_another_model(rebuilt):
    """A leader without an allocated model runs on its role's model."""
    request = _request(_model("model-b" if rebuilt else "model-a"))
    manager, agent = _paused_manager(None, request)
    agent.harness = SimpleNamespace(
        agent_spec=SimpleNamespace(model=TeamModelConfig.model_validate(_model("model-a")))
    )
    await manager.pool.add(
        ActiveTeam(
            team_name=TEAM,
            agent=agent,
            current_session_id="paused-session",
            state=RuntimeState.PAUSED,
        )
    )

    with (
        patch.object(
            TeamRuntimeManager,
            "_inspect_session",
            AsyncMock(return_value=(True, True, "created")),
        ),
        patch.object(
            TeamRuntimeManager, "_apply_action", AsyncMock(return_value=SimpleNamespace(agent=None))
        ) as apply_action,
    ):
        await manager.activate(request, "paused-session", None)

    expected = RunActionKind.COLD_RECOVER if rebuilt else RunActionKind.RESUME_FROM_PAUSE
    assert apply_action.await_args.args[0].kind is expected
    assert manager.stop_team.await_count == (1 if rebuilt else 0)


def test_clear_member_model_ref_only_matches_the_named_model():
    options = '{"model_ref": {"model_name": "model-a", "model_index": 0}, "lifetime": "dormant"}'

    is_changed, cleared = clear_member_model_ref_for_model(options, "model-a")
    assert is_changed is True
    assert get_member_model_ref(SimpleNamespace(options=cleared)) is None
    assert '"lifetime": "dormant"' in cleared

    assert clear_member_model_ref_for_model(options, "model-b") == (False, options)
    assert clear_member_model_ref_for_model(None, "model-a") == (False, None)


@pytest.mark.asyncio
async def test_member_rows_on_the_old_model_follow_the_default_again():
    token = set_session_id("switch_rows")
    database = TeamDatabase(DatabaseConfig(db_type=DatabaseType.SQLITE, connection_string=":memory:"))
    try:
        await database.initialize()
        await database.team.create_team(team_name=TEAM, display_name=TEAM, leader_member_name="leader")
        for name, model in (("follower", "model-a"), ("pinned", "model-c")):
            await database.member.create_member(
                member_name=name,
                team_name=TEAM,
                display_name=name,
                agent_card=AgentCard(name=name).model_dump_json(),
                status="ready",
                options=f'{{"model_ref": {{"model_name": "{model}", "model_index": 0}}}}',
            )

        changed = await database.member.clear_member_model_refs_for_model(TEAM, "model-a")

        assert changed == ["follower"]
        rows = {row.member_name: row for row in await database.member.get_team_members(TEAM)}
        assert get_member_model_ref(rows["follower"]) is None
        assert get_member_model_ref(rows["pinned"]).model_name == "model-c"
        # Repeating the migration has nothing left to change.
        assert await database.member.clear_member_model_refs_for_model(TEAM, "model-a") == []
    finally:
        await database.close()
        reset_session_id(token)


@pytest.mark.asyncio
async def test_leader_migrates_member_rows_before_restarting_members():
    session = _checkpoint(_model("model-a"))
    merge_pending_model_remap(session, TEAM, "model-a")
    backend = SimpleNamespace(
        team_name=TEAM,
        db=SimpleNamespace(
            member=SimpleNamespace(clear_member_model_refs_for_model=AsyncMock(return_value=["follower"]))
        ),
    )
    kernel = SimpleNamespace(
        _host=SimpleNamespace(
            session_manager=SimpleNamespace(team_session=session),
            team_name=TEAM,
            member_name="leader",
        )
    )

    await CoordinationKernel._migrate_member_models(kernel, backend)

    backend.db.member.clear_member_model_refs_for_model.assert_awaited_once_with(TEAM, "model-a")
    assert read_pending_model_remap(session, TEAM) is None

    # Without a marker there is nothing to migrate.
    await CoordinationKernel._migrate_member_models(kernel, backend)
    assert backend.db.member.clear_member_model_refs_for_model.await_count == 1


@pytest.mark.asyncio
async def test_marker_survives_saving_the_leader_configuration():
    from openjiuwen.agent_teams.agent.recovery_manager import RecoveryManager

    session = _checkpoint(_model("model-a"))
    merge_pending_model_remap(session, TEAM, "model-a")
    configurator = SimpleNamespace(
        spec=_request(_model("model-b")),
        ctx=TeamRuntimeContext.model_validate(
            {
                "role": "leader",
                "member_name": "leader",
                "team_spec": {"team_name": TEAM, "display_name": TEAM},
            }
        ),
        team_name=TEAM,
        model_allocator=None,
    )

    RecoveryManager(configurator, None).persist_leader_config(session)

    assert read_pending_model_remap(session, TEAM) == "model-a"


class _FakeHarness:
    """Stand-in for a member runtime that records what the switch does to it."""

    def __init__(self, model: TeamModelConfig | None):
        self.agent_spec = SimpleNamespace(model=model)
        self.replaced_with: list[TeamModelConfig] = []
        self.clients: list[object] = []

    def replace_model(self, model: TeamModelConfig, *, client: object = None) -> None:
        # The real harness records the new model in its spec, then swaps the client.
        self.agent_spec.model = model
        self.replaced_with.append(model)
        self.clients.append(client)


def _fake_agent(name: str, model: TeamModelConfig | None, *, leader: bool = False):
    """A team agent with the surface the in-place switch relies on."""
    harness = _FakeHarness(model)
    agent = SimpleNamespace(
        member_name=name,
        harness=harness,
        runtime_context=SimpleNamespace(member_model=model),
        coordination=SimpleNamespace(
            pause_polls=AsyncMock(return_value=True),
            resume_polls=AsyncMock(),
            enqueue_initial_task_poll=AsyncMock(),
        ),
        has_pending_interrupt=lambda: False,
        has_in_flight_round=lambda: False,
        is_agent_running=lambda: False,
        apply_member_model=Mock(),
    )

    def apply_member_model(model, *, client=None):
        # The real method moves the context and the harness to the new model.
        agent.runtime_context.member_model = model.model_copy(deep=True)
        agent.harness.replace_model(model, client=client)

    agent.apply_member_model.side_effect = apply_member_model
    if leader:
        session = create_agent_team_session(session_id=f"switch_live_{uuid.uuid4().hex}", team_id=TEAM)
        clear_rows = AsyncMock(return_value=[])
        agent.session_manager = SimpleNamespace(team_session=session)
        agent.team_backend = SimpleNamespace(
            team_name=TEAM,
            db=SimpleNamespace(member=SimpleNamespace(clear_member_model_refs_for_model=clear_rows)),
        )
        agent.spawn_manager = SimpleNamespace(spawned_handles={})
        agent.apply_session_model = Mock()
        agent.persist_team_state = Mock()
        agent.session = session
        agent.clear_rows = clear_rows
    return agent


async def _pooled(leader, *, state=RuntimeState.RUNNING, session_id="live-session") -> TeamRuntimeManager:
    manager = TeamRuntimeManager()
    await manager.pool.add(
        ActiveTeam(team_name=TEAM, agent=leader, current_session_id=session_id, state=state)
    )
    return manager


async def _running_team():
    """A pooled idle team: the leader and two members on model-a, one on model-c."""
    leader = _fake_agent("leader", TeamModelConfig.model_validate(_model("model-a")), leader=True)
    follower = _fake_agent("follower", TeamModelConfig.model_validate(_model("model-a")))
    pinned = _fake_agent("pinned", TeamModelConfig.model_validate(_model("model-c")))
    leader.spawn_manager.spawned_handles = {
        "follower": SimpleNamespace(is_alive=True, agent_ref=follower),
        "pinned": SimpleNamespace(is_alive=True, agent_ref=pinned),
        "stopped": SimpleNamespace(is_alive=False, agent_ref=None),
    }
    manager = await _pooled(leader)
    return manager, leader, follower, pinned


@pytest.mark.asyncio
async def test_switch_model_moves_the_leaders_team_and_releases_everything():
    manager, leader, follower, pinned = await _running_team()
    replaced = AsyncMock()
    events: list[str] = []
    leader.apply_session_model.side_effect = lambda *a, **k: events.append("records")
    leader.clear_rows.side_effect = lambda *a, **k: events.append("member rows")

    result = await manager.switch_model(
        TEAM, "live-session", _request(_model("model-b")), on_model_replaced=replaced
    )

    assert result == ModelSwitchResult("switched")
    # Saved records and member rows first, then the running agents.
    assert events == ["records", "member rows"]
    leader.clear_rows.assert_awaited_once_with(TEAM, "model-a")
    leader.persist_team_state.assert_called_once()
    assert leader.apply_session_model.call_args.args[0].model_client_config.model_name == "model-b"
    # The leader and the member that followed the old model are replaced; the
    # member on a model of its own is left alone.
    assert [agent.apply_member_model.call_count for agent in (leader, follower, pinned)] == [1, 1, 0]
    assert replaced.await_count == 2
    follower.coordination.enqueue_initial_task_poll.assert_awaited_once()
    pinned.coordination.enqueue_initial_task_poll.assert_not_awaited()
    leader.coordination.enqueue_initial_task_poll.assert_not_awaited()
    # Each agent received a client built before anything was changed.
    assert [agent.harness.clients[0].model_config.model_name for agent in (leader, follower)] == ["model-b", "model-b"]
    # The request names a pool, so the team takes it.
    assert [entry.model_name for entry in leader.apply_session_model.call_args.kwargs["pool"]] == ["model-b", "model-a"]
    assert pinned.harness.clients == []
    # The polls this call paused are running again.
    for agent in (leader, follower, pinned):
        agent.coordination.resume_polls.assert_awaited_once()


@pytest.mark.asyncio
async def test_switch_model_leaves_the_team_pool_alone_when_the_request_names_none():
    manager, leader, follower, pinned = await _running_team()
    request = _request(_model("model-b"))
    request.model_pool = []

    result = await manager.switch_model(TEAM, "live-session", request)

    assert result == ModelSwitchResult("switched")
    # ``None`` keeps the team's pool; an empty list would replace it with none.
    assert leader.apply_session_model.call_args.kwargs["pool"] is None


@pytest.mark.asyncio
async def test_switches_for_one_team_run_one_after_the_other(monkeypatch):
    """A second switch finds the team as the first one left it."""
    _no_wait(monkeypatch)
    manager, leader, follower, pinned = await _running_team()
    rounds = iter((True, False))
    follower.has_in_flight_round = lambda: next(rounds, False)

    first = asyncio.create_task(manager.switch_model(TEAM, "live-session", _request(_model("model-b"))))
    second = asyncio.create_task(manager.switch_model(TEAM, "live-session", _request(_model("model-c"))))
    results = await asyncio.gather(first, second)

    assert results == [ModelSwitchResult("switched"), ModelSwitchResult("switched")]
    # The second switch moved the leader and the follower from model-b to model-c.
    assert [_name(agent_model(agent)) for agent in (leader, follower)] == ["model-c", "model-c"]
    assert pinned.apply_member_model.call_count == 0
    # Each switch paused and resumed the polls of every agent itself.
    for agent in (leader, follower, pinned):
        assert agent.coordination.pause_polls.await_count == 2
        assert agent.coordination.resume_polls.await_count == 2


def _no_wait(monkeypatch) -> None:
    """Make the switch's wait instantaneous."""
    monkeypatch.setattr(manager_module, "_MODEL_SWITCH_ROUND_WAIT_SECONDS", 0)


@pytest.mark.asyncio
async def test_switch_model_waits_for_a_round_that_is_executing(monkeypatch):
    """A round that is running when the message arrives ends on the old model; the switch comes after it."""
    _no_wait(monkeypatch)
    manager, leader, follower, pinned = await _running_team()
    checks = iter((True, True, False))
    events: list[str] = []

    def executing():
        running = next(checks, False)
        if not running:
            events.append("round ended")
        return running

    follower.has_in_flight_round = executing
    follower.apply_member_model.side_effect = lambda *a, **k: events.append("follower replaced")

    result = await manager.switch_model(TEAM, "live-session", _request(_model("model-b")))

    assert result == ModelSwitchResult("switched")
    assert events.index("round ended") < events.index("follower replaced")
    # No poll can start another round while the switch waits.
    follower.coordination.pause_polls.assert_awaited_once()
    follower.coordination.resume_polls.assert_awaited_once()


@pytest.mark.asyncio
async def test_switch_model_stops_waiting_when_the_team_stops_running(monkeypatch):
    """The user can stop the team while the switch waits for a round."""
    _no_wait(monkeypatch)
    manager, leader, follower, pinned = await _running_team()
    entry = await manager.pool.get(TEAM)

    def executing():
        entry.state = RuntimeState.PAUSED
        return True

    follower.has_in_flight_round = executing

    result = await manager.switch_model(TEAM, "live-session", _request(_model("model-b")))

    assert result == ModelSwitchResult("failed", "the team is not running in this process")
    leader.apply_session_model.assert_not_called()
    assert follower.apply_member_model.call_count == 0
    follower.coordination.resume_polls.assert_awaited_once()


@pytest.mark.asyncio
async def test_switch_model_is_refused_while_an_agent_waits_for_the_user():
    """A round suspended until the user answers does not end by itself, so the switch does not wait for it."""
    manager, leader, follower, pinned = await _running_team()
    follower.has_pending_interrupt = lambda: True

    result = await manager.switch_model(TEAM, "live-session", _request(_model("model-b")))

    assert result == ModelSwitchResult("busy")
    leader.apply_session_model.assert_not_called()
    leader.clear_rows.assert_not_awaited()
    assert follower.apply_member_model.call_count == 0
    assert read_pending_model_remap(leader.session, TEAM) is None
    follower.coordination.resume_polls.assert_awaited_once()


@pytest.mark.asyncio
async def test_switch_model_leaves_polls_alone_that_were_paused_by_someone_else():
    """Polls paused for a standby team, for example, must not be resumed by the switch."""
    manager, leader, follower, pinned = await _running_team()
    leader.coordination.pause_polls = AsyncMock(return_value=False)

    result = await manager.switch_model(TEAM, "live-session", _request(_model("model-b")))

    assert result == ModelSwitchResult("switched")
    leader.coordination.resume_polls.assert_not_awaited()
    follower.coordination.resume_polls.assert_awaited_once()


class _UnbuildableModel(TeamModelConfig):
    def build(self):
        raise RuntimeError("client could not be built")


@pytest.mark.asyncio
async def test_switch_model_changes_nothing_when_a_client_cannot_be_built():
    manager, leader, follower, pinned = await _running_team()
    request = _request(_model("model-b"))
    request.agents["leader"].model = _UnbuildableModel.model_validate(_model("model-b"))

    with pytest.raises(RuntimeError, match="client could not be built"):
        await manager.switch_model(TEAM, "live-session", request)

    leader.apply_session_model.assert_not_called()
    leader.clear_rows.assert_not_awaited()
    assert leader.apply_member_model.call_count == 0
    assert follower.harness.replaced_with == []
    assert read_pending_model_remap(leader.session, TEAM) is None
    leader.coordination.resume_polls.assert_awaited_once()


@pytest.mark.asyncio
async def test_team_still_runs_its_old_model_when_the_switch_stops_before_the_agents():
    """Saving the records changes the leader's context first. The model it runs on is the one its harness has."""
    manager, leader, follower, pinned = await _running_team()
    # The real method saves the leader's context along with the records.
    leader.apply_session_model.side_effect = lambda model, *a, **k: setattr(
        leader.runtime_context, "member_model", model.model_copy(deep=True)
    )
    leader.persist_team_state.side_effect = RuntimeError("checkpoint could not be written")

    with pytest.raises(RuntimeError, match="checkpoint could not be written"):
        await manager.switch_model(TEAM, "live-session", _request(_model("model-b")))

    assert _name(agent_model(leader)) == "model-a"
    assert leader.apply_member_model.call_count == 0

    # The user sends the message again: the switch is tried again and finishes.
    leader.persist_team_state.side_effect = None
    result = await manager.switch_model(TEAM, "live-session", _request(_model("model-b")))

    assert result == ModelSwitchResult("switched")
    assert _name(agent_model(leader)) == "model-b"
    assert _name(agent_model(follower)) == "model-b"


@pytest.mark.asyncio
async def test_switch_model_fails_when_the_team_is_not_running_here():
    _, leader, _, _ = await _running_team()
    manager = await _pooled(leader, state=RuntimeState.PAUSED)

    paused = await manager.switch_model(TEAM, "live-session", _request(_model("model-b")))
    other_session = await manager.switch_model(TEAM, "another-session", _request(_model("model-b")))

    assert paused == ModelSwitchResult("failed", "the team is not running in this process")
    assert other_session == paused
    leader.apply_session_model.assert_not_called()


@pytest.mark.asyncio
async def test_switch_model_fails_for_a_member_in_another_process():
    manager, leader, follower, pinned = await _running_team()
    leader.spawn_manager.spawned_handles["remote"] = SimpleNamespace(is_alive=True, agent_ref=None)

    result = await manager.switch_model(TEAM, "live-session", _request(_model("model-b")))

    assert result.kind == "failed"
    assert "remote" in result.detail
    leader.apply_session_model.assert_not_called()


class _ExternalRuntime:
    """Stand-in for the runtime of an external CLI member: it cannot replace its model."""

    async def send(self, content, *, immediate: bool = False) -> None:
        return None


@pytest.mark.asyncio
async def test_switch_model_fails_when_an_agent_runs_on_a_third_party_runtime():
    manager, leader, follower, pinned = await _running_team()
    external = _fake_agent("cli-member", TeamModelConfig.model_validate(_model("model-a")))
    external.harness = _ExternalRuntime()
    leader.spawn_manager.spawned_handles["cli-member"] = SimpleNamespace(is_alive=True, agent_ref=external)

    result = await manager.switch_model(TEAM, "live-session", _request(_model("model-b")))

    assert result.kind == "failed"
    assert "cli-member" in result.detail
    leader.apply_session_model.assert_not_called()
    leader.coordination.pause_polls.assert_not_awaited()
    external.apply_member_model.assert_not_called()


@pytest.mark.asyncio
async def test_switch_model_does_nothing_when_the_requested_model_is_the_current_one():
    manager, leader, follower, pinned = await _running_team()

    result = await manager.switch_model(TEAM, "live-session", _request(_model("model-a")))

    assert result == ModelSwitchResult("switched")
    leader.apply_session_model.assert_not_called()
    leader.coordination.pause_polls.assert_not_awaited()
