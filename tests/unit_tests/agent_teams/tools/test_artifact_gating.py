# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for #28 artifact gating, waiting registration and event wake-up."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio

from openjiuwen.agent_teams.agent.coordination.handlers import StaleTaskHandler, TaskBoardHandler
from openjiuwen.agent_teams.agent.infra import TeamInfra
from openjiuwen.agent_teams.context import reset_session_id, set_session_id
from openjiuwen.agent_teams.messager import Messager
from openjiuwen.agent_teams.schema.events import (
    EventMessage,
    TeamEvent,
    WorkspaceArtifactEvent,
)
from openjiuwen.agent_teams.schema.status import MemberMode, MemberStatus, TaskStatus
from openjiuwen.agent_teams.schema.task import TaskGraphSpec
from openjiuwen.agent_teams.schema.team import TeamRole
from openjiuwen.agent_teams.tools.database import DatabaseConfig, DatabaseType, TeamDatabase
from openjiuwen.agent_teams.tools.task_manager import TeamTaskManager
from openjiuwen.agent_teams.tools.tool_task import WaitForArtifactTool
from openjiuwen.agent_teams.tools.locales import make_translator
from openjiuwen.core.single_agent import AgentCard

TEAM = "artifact_team"
LEADER = "leader"
DEV_1 = "dev-1"
DEV_2 = "dev-2"


@pytest_asyncio.fixture
async def db():
    token = set_session_id("artifact_session")
    database = TeamDatabase(DatabaseConfig(db_type=DatabaseType.SQLITE, connection_string=":memory:"))
    try:
        await database.initialize()
        await database.team.create_team(team_name=TEAM, display_name="Artifact Team", leader_member_name=LEADER)
        for name in (LEADER, DEV_1, DEV_2):
            await database.member.create_member(
                member_name=name,
                team_name=TEAM,
                display_name=name,
                agent_card=AgentCard().model_dump_json(),
                status="READY",
                mode=MemberMode.BUILD_MODE.value,
            )
        yield database
    finally:
        reset_session_id(token)
        await database.close()


@pytest.fixture
def bus():
    return AsyncMock(spec=Messager)


class FakeHost:
    def __init__(self):
        self.delivered = []
        self.idle = None

    def is_agent_ready(self):
        return True

    def is_agent_running(self):
        return False

    def idle_seconds(self):
        return self.idle

    def has_in_flight_round(self):
        return False

    def has_pending_interrupt(self):
        return False

    async def deliver_input(self, content, *, use_steer=True):
        self.delivered.append(str(content))


class FakePoll:
    def __init__(self):
        self.resumed = 0

    async def pause_polls(self):
        return None

    async def resume_polls(self):
        self.resumed += 1


def _blueprint(member_name, role, timeout=600):
    return SimpleNamespace(
        member_name=member_name,
        role=role,
        lifecycle="temporary",
        team_spec=SimpleNamespace(dispatch_mode="autonomous"),
        spec=SimpleNamespace(
            reliability=None,
            stale_claim_idle_timeout=timeout,
            stale_pending_idle_timeout=timeout,
        ),
    )


def _manager(db, bus, member_name, outputs=None):
    return TeamTaskManager(
        team_name=TEAM,
        member_name=member_name,
        db=db,
        messager=bus,
        team_outputs_dir=str(outputs) if outputs is not None else None,
    )


@pytest.mark.asyncio
@pytest.mark.level0
async def test_missing_required_artifact_keeps_downstream_blocked_and_emits_event(db, bus, tmp_path):
    outputs = tmp_path / "outputs"
    outputs.mkdir()
    leader = _manager(db, bus, LEADER, outputs)
    assert (
        await leader.add_graph(
            [
                TaskGraphSpec(title="up", content="c", task_id="up", assignee=DEV_2),
                TaskGraphSpec(
                    title="down",
                    content="c",
                    task_id="down",
                    assignee=DEV_1,
                    depends_on=("up",),
                    requires_artifacts=("report.md",),
                ),
            ]
        )
    ).ok
    upstream = _manager(db, bus, DEV_2, outputs)
    assert (await upstream.claim("up")).ok

    result = await upstream.complete("up")

    assert result.ok
    assert (await leader.get("up")).status == TaskStatus.COMPLETED.value
    down = await leader.get("down")
    assert down.status == TaskStatus.BLOCKED.value
    validation = json.loads(down.artifact_validation)
    assert validation["status"] == "missing"
    assert validation["missing"] == ["report.md"]
    deps = await leader.get_dependencies("down")
    assert [dep.resolved for dep in deps] == [False]
    published = [call.kwargs.get("message") for call in bus.publish.await_args_list]
    assert any(msg.event_type == TeamEvent.TASK_ARTIFACTS_MISSING for msg in published if msg is not None)

    (outputs / "report.md").write_text("done", encoding="utf-8")
    unblocked = await leader.recheck_artifact_dependencies()

    assert [task.task_id for task in unblocked] == ["down"]
    down = await leader.get("down")
    assert down.status == TaskStatus.PENDING.value
    assert json.loads(down.artifact_validation)["status"] == "passed"


@pytest.mark.asyncio
@pytest.mark.level0
async def test_present_required_artifact_unblocks_normally(db, bus, tmp_path):
    outputs = tmp_path / "outputs"
    outputs.mkdir()
    (outputs / "report.md").write_text("done", encoding="utf-8")
    leader = _manager(db, bus, LEADER, outputs)
    assert (
        await leader.add_graph(
            [
                TaskGraphSpec(title="up", content="c", task_id="up", assignee=DEV_2),
                TaskGraphSpec(
                    title="down",
                    content="c",
                    task_id="down",
                    depends_on=("up",),
                    requires_artifacts=("report.md",),
                ),
            ]
        )
    ).ok
    upstream = _manager(db, bus, DEV_2, outputs)
    assert (await upstream.claim("up")).ok

    assert (await upstream.complete("up")).ok

    assert (await leader.get("down")).status == TaskStatus.PENDING.value


@pytest.mark.asyncio
@pytest.mark.level0
async def test_wait_for_artifact_tool_registers_and_artifact_event_wakes(db, bus):
    manager = _manager(db, bus, DEV_1)
    task = await manager.add(title="waiting", content="c", task_id="wait-1")
    assert (await manager.assign("wait-1", DEV_1)).ok
    tool = WaitForArtifactTool(manager, make_translator("en"))

    result = await tool.invoke({"task_id": "wait-1", "waiting_on": "artifact:report.md"})

    assert result.success, result.error
    assert (await manager.get("wait-1")).waiting_on == "artifact:report.md"

    host, poll = FakeHost(), FakePoll()
    infra = TeamInfra()
    infra.task_manager = manager
    handler = TaskBoardHandler(host, _blueprint(DEV_1, TeamRole.TEAMMATE), infra, poll)
    event = EventMessage.from_event(
        WorkspaceArtifactEvent(
            team_name=TEAM,
            member_name=DEV_2,
            artifact_path="artifacts/2026/report.md",
        )
    )

    await handler.on_workspace_artifact_updated(event)

    assert any("artifact-ready" in item for item in host.delivered)
    assert (await manager.get("wait-1")).waiting_on is None


@pytest.mark.asyncio
@pytest.mark.level1
async def test_completed_task_event_wakes_waiting_on_task(db, bus):
    manager = _manager(db, bus, DEV_1)
    await manager.add(title="down", content="c", task_id="down")
    assert (await manager.assign("down", DEV_1)).ok
    assert (await manager.set_waiting_on("down", "task:up")).ok
    host, poll = FakeHost(), FakePoll()
    infra = TeamInfra()
    infra.task_manager = manager
    handler = TaskBoardHandler(host, _blueprint(DEV_1, TeamRole.TEAMMATE), infra, poll)

    await handler.on_task_board_event(
        EventMessage.from_event(TeamEvent.TASK_COMPLETED if False else __import__(
            "openjiuwen.agent_teams.schema.events", fromlist=["TaskCompletedEvent"]
        ).TaskCompletedEvent(team_name=TEAM, member_name=DEV_2, task_id="up"))
    )

    assert any("task-ready" in item for item in host.delivered)
    assert (await manager.get("down")).waiting_on is None


@pytest.mark.level1
def test_stale_timeout_can_be_overridden_by_env(monkeypatch):
    monkeypatch.setenv("SWARM_STALE_CLAIM_IDLE_TIMEOUT", "90")
    monkeypatch.setenv("SWARM_STALE_PENDING_IDLE_TIMEOUT", "120")
    handler = StaleTaskHandler(
        FakeHost(),
        _blueprint(LEADER, TeamRole.LEADER),
        TeamInfra(),
        FakePoll(),
    )

    assert handler._idle_claim_seconds == 90.0
    assert handler._idle_pending_seconds == 120.0
