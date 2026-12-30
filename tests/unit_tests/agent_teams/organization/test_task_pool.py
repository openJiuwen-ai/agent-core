# coding: utf-8

import asyncio
from collections import deque
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import select

from openjiuwen.agent_teams.messager.base import MessagerTransportConfig
from openjiuwen.agent_teams.messager.inprocess import InProcessMessager
from openjiuwen.agent_teams.organization.events import (
    OrgEvent,
    OrgEventMessage,
    OrgLeaderMessageEvent,
    OrgTaskClaimedEvent,
    OrgTaskCompletedEvent,
    OrgTaskCreatedEvent,
    OrgTaskDelegatedEvent,
    OrgTaskDescriptionRevisedEvent,
    OrgTaskFailedEvent,
    OrgTaskReviewedEvent,
    OrgTaskReviewRequestedEvent,
    OrgTopic,
)
from openjiuwen.agent_teams.organization.pool import clear_process_org_managers, get_process_org_manager
from openjiuwen.agent_teams.organization.runtime import OrganizationRuntimeManager
from openjiuwen.agent_teams.paths import organization_workspace_dir
from openjiuwen.agent_teams.organization.schema import (
    ORG_TASK_LEGACY_STATUS_FAILURE_CODES,
    OrgAssignmentType,
    OrgSummaryExecutionRecord,
    OrgSummaryExecutionStatus,
    OrgSummaryTeamRecord,
    OrgTaskAggregationMode,
    OrgTaskCreator,
    OrgTaskEventRecord,
    OrgTaskFailureCode,
    OrgTaskRecord,
    OrgTaskReviewStatus,
    OrgTaskStatus,
)
from openjiuwen.agent_teams.organization.task_pool import OrgTaskManager
from openjiuwen.agent_teams.organization.tools import (
    OrgCreateSummaryExecutionTool,
    OrgCreateTaskTool,
    OrgListAvailableTeamsTool,
    OrgListConfiguredTeamsTool,
    OrgListLeaderMessagesTool,
    OrgReviewTaskTool,
    OrgSummaryCompleteTool,
    OrgSummaryGetInputsTool,
    OrgUpdateTaskTool,
    OrgViewChildTasksTool,
    OrgViewPendingReviewsTool,
)
from openjiuwen.agent_teams.runtime.manager import TeamRuntimeManager
from openjiuwen.agent_teams.runtime.pool import ActiveTeam, RuntimeState
from openjiuwen.agent_teams.schema.events import EventMessage
from openjiuwen.agent_teams.tools.database import DatabaseConfig, DatabaseType, TeamDatabase
from openjiuwen.agent_teams.tools.database.engine import get_current_time


class FakeMessager:
    def __init__(self) -> None:
        self.published = []
        self.subscriptions = []

    async def publish(self, topic_id, message):
        self.published.append((topic_id, message))

    async def subscribe(self, topic_id, handler):
        self.subscriptions.append((topic_id, handler))


def test_summary_input_tool_creates_its_final_tool_card() -> None:
    """Ensure the Summary Team input tool creates its final card during construction."""
    manager = SimpleNamespace()
    summary_tool = OrgSummaryGetInputsTool(manager, "team-1", "leader-1")

    assert summary_tool.card.id == "team_org.org_summary_get_inputs"
    assert summary_tool.card.name == "org_summary_get_inputs"


def test_optional_organization_tool_schemas_use_empty_required_arrays() -> None:
    """Keep no-argument Organization tools valid for strict OpenAI function schemas."""
    runtime = SimpleNamespace()
    manager = SimpleNamespace()
    message_service = SimpleNamespace()
    tools = [
        OrgListAvailableTeamsTool(runtime, "team-1", "session-1"),
        OrgListConfiguredTeamsTool(runtime, "team-1", "session-1"),
        OrgListLeaderMessagesTool(manager, "team-1", "leader-1", message_service),
        OrgViewPendingReviewsTool(manager, "team-1", "leader-1"),
    ]

    assert all(tool.card.input_params["required"] == [] for tool in tools)


class FakeHarness:
    def __init__(self) -> None:
        self.tools = []
        self.system_prompt_builder = FakePromptBuilder()

    def add_tool(self, tool) -> None:
        self.tools.append(tool)

    def remove_tool(self, name) -> None:
        self.tools = [tool for tool in self.tools if tool.card.name != name]


class FakePromptBuilder:
    def __init__(self) -> None:
        self.sections = {}

    def add_section(self, section) -> None:
        self.sections[section.name] = section

    def remove_section(self, name) -> None:
        self.sections.pop(name, None)


class FakeBackend:
    def __init__(self, *, team_name, leader_id, db, messager) -> None:
        self.team_name = team_name
        self.member_name = leader_id
        self.leader_member_name = leader_id
        self.is_leader = True
        self.db = db
        self.messager = messager
        self.org_task_manager = None
        self.org_message_service = None


class FakeAgent:
    def __init__(self, backend) -> None:
        self.team_backend = backend
        self.member_name = backend.member_name
        self.harness = FakeHarness()
        self.spec = type("Spec", (), {"metadata": {"capabilities": ["analysis"]}})()
        self._user_input_delivered = None

    def arm_user_input_delivery(self):
        self._user_input_delivered = asyncio.Event()
        return self._user_input_delivered

    def note_user_input_delivered(self) -> None:
        event = self._user_input_delivered
        if event is not None and not event.is_set():
            event.set()

    def clear_user_input_delivery(self) -> None:
        self._user_input_delivered = None


@pytest_asyncio.fixture
async def org_manager():
    db = TeamDatabase(DatabaseConfig(db_type=DatabaseType.SQLITE, connection_string=":memory:"))
    messager = FakeMessager()
    manager = OrgTaskManager(
        db=db,
        organization_id="org-1",
        messager=messager,
        session_id="session-1",
    )
    yield manager, messager
    await db.close()


@pytest_asyncio.fixture
async def active_organization_runtime():
    clear_process_org_managers()
    db = TeamDatabase(DatabaseConfig(db_type=DatabaseType.SQLITE, connection_string=":memory:"))
    runtime = TeamRuntimeManager()
    session_id = "session-organization"
    agents = {}
    for team_id in ("team-a", "team-b", "team-c"):
        backend = FakeBackend(
            team_name=team_id,
            leader_id=f"leader-{team_id}",
            db=db,
            messager=FakeMessager(),
        )
        agent = FakeAgent(backend)
        agents[team_id] = agent
        await runtime.pool.add(
            ActiveTeam(
                team_name=team_id,
                agent=agent,
                current_session_id=session_id,
                state=RuntimeState.PAUSED,
            )
        )
    org_runtime = OrganizationRuntimeManager(runtime)
    yield org_runtime, agents, session_id
    await org_runtime.close()
    clear_process_org_managers()
    await db.close()


def _org1_creators():
    return (
        OrgTaskCreator(
            creator_type="client",
            creator_id="client-1",
            organization_id="org-1",
        ),
        OrgTaskCreator(
            creator_type="team_leader",
            creator_id="leader-a",
            organization_id="org-1",
            team_id="team-a",
        ),
    )


async def _seed_org1_parent_child(manager, *, parent_id: str, child_id: str):
    parent_creator, leader_creator = _org1_creators()
    await manager.create_task(
        task_id=parent_id,
        title=parent_id,
        description=parent_id,
        required_capabilities=["coordination"],
        created_by=parent_creator,
    )
    await manager.claim_task(task_id=parent_id, team_id="team-a")
    await _select_hierarchical_aggregation(manager, root_task_id=parent_id)
    await manager.create_task(
        task_id=child_id,
        parent_task_id=parent_id,
        title=child_id,
        description=child_id,
        required_capabilities=["analysis"],
        created_by=leader_creator,
    )
    await manager.claim_task(task_id=child_id, team_id="team-b")
    return leader_creator


async def _seed_two_team_org(runtime, agents, session_id: str, org_id: str):
    await runtime.create_organization(
        organization_id=org_id,
        owner_team_id="team-a",
        session_id=session_id,
    )
    await runtime.invite_team(
        organization_id=org_id,
        inviter_team_id="team-a",
        target_team_id="team-b",
        session_id=session_id,
    )
    manager = agents["team-a"].team_backend.org_task_manager
    leader = OrgTaskCreator(
        creator_type="team_leader",
        creator_id="leader-team-a",
        organization_id=org_id,
        team_id="team-a",
    )
    return manager, leader


async def _create_claimed_parent(manager, *, org_id: str, parent_id: str):
    await manager.create_task(
        task_id=parent_id,
        title=parent_id,
        description=parent_id,
        required_capabilities=["coordination"],
        created_by=OrgTaskCreator(
            creator_type="client",
            creator_id="client",
            organization_id=org_id,
        ),
    )
    await manager.claim_task(task_id=parent_id, team_id="team-a")
    await _select_hierarchical_aggregation(manager, root_task_id=parent_id)


async def _select_hierarchical_aggregation(manager, *, root_task_id: str, start: bool = True) -> None:
    """Make the Root Leader's HIERARCHICAL choice explicit in test setup."""
    selected = await manager.set_root_aggregation_mode(
        task_id=root_task_id,
        team_id="team-a",
        leader_id="leader-a",
        aggregation_mode=OrgTaskAggregationMode.HIERARCHICAL,
    )
    assert selected.ok
    if start:
        assert (await manager.start_task(task_id=root_task_id, team_id="team-a")).ok


async def _select_summary_aggregation(manager, *, root_task_id: str, leader: OrgTaskCreator) -> None:
    """Select SUMMARY_TEAM through the same Root Leader path used by the organization tool."""
    selected = await manager.set_root_aggregation_mode(
        task_id=root_task_id,
        team_id=leader.team_id or "",
        leader_id=leader.creator_id,
        aggregation_mode=OrgTaskAggregationMode.SUMMARY_TEAM,
    )
    assert selected.ok
    assert (await manager.start_task(task_id=root_task_id, team_id=leader.team_id or "")).ok


async def _create_claimed_child(manager, *, creator, parent_id: str, child_id: str, claim: bool = True):
    created = await manager.create_task(
        task_id=child_id,
        parent_task_id=parent_id,
        title=child_id,
        description=child_id,
        required_capabilities=["analysis"],
        created_by=creator,
    )
    assert created.ok, created.reason
    if claim:
        claimed = await manager.claim_task(task_id=child_id, team_id="team-b")
        assert claimed.ok, claimed.reason


def _capture_org_turns(runtime):
    turns = []

    async def run_organization_turn(**kwargs):
        turns.append(kwargs)
        return True

    runtime._team_runtime_manager.run_organization_turn = run_organization_turn
    return turns


async def _emit_team_task_event(agents, session_id: str, org_id: str, event, *, team_id: str = "team-a"):
    topic_id = OrgTopic.TASK.build(session_id, org_id)
    handler = next(
        handler for topic, handler in agents[team_id].team_backend.messager.subscriptions if topic == topic_id
    )
    await handler(EventMessage.model_validate(OrgEventMessage.from_event(event).model_dump()))
    # A wake now re-reads durable task/review state before running its turn.
    await asyncio.sleep(0.05)


async def _rebind_owner_after_clear(runtime, agents, session_id: str):
    """Simulate parent-team restart: clear membership, rebuild owner, ensure_team_binding."""
    runtime._scheduled_parent_reviews.clear()
    runtime._leader_turn_queues.clear()
    runtime._team_organizations.clear()
    original = agents["team-a"].team_backend
    recovered_backend = FakeBackend(
        team_name="team-a",
        leader_id="leader-team-a",
        db=original.db,
        messager=FakeMessager(),
    )
    recovered_agent = FakeAgent(recovered_backend)
    await runtime._team_runtime_manager.pool.add(
        ActiveTeam(
            team_name="team-a",
            agent=recovered_agent,
            current_session_id=session_id,
            state=RuntimeState.PAUSED,
        )
    )
    turns = _capture_org_turns(runtime)
    assert await runtime.ensure_team_binding(
        team_id="team-a",
        session_id=session_id,
        agent=recovered_agent,
    )
    await asyncio.sleep(0.05)
    return turns


@pytest.mark.asyncio
async def test_organization_events_reach_teams_with_same_leader_node_id():
    """Organization listeners must not overwrite each other when Team leaders share a node ID."""
    runtime = OrganizationRuntimeManager(TeamRuntimeManager())
    manager = SimpleNamespace(organization_id="org-shared-leader")
    session_id = "session-shared-leader"
    captured: list[str] = []
    runtime._schedule_claimed_task_execution_turn = lambda **kwargs: captured.append(kwargs["team_id"])
    publisher = InProcessMessager(config=MessagerTransportConfig(node_id="publisher"))

    try:
        for team_id in ("team-a", "team-b"):
            backend = SimpleNamespace(
                team_name=team_id,
                messager=InProcessMessager(config=MessagerTransportConfig(node_id="team-leader")),
            )
            await runtime._subscribe_team_events(backend, manager, session_id, capabilities=set())

        for team_id in ("team-a", "team-b"):
            await publisher.publish(
                OrgTopic.TASK.build(session_id, manager.organization_id),
                EventMessage.model_validate(
                    OrgEventMessage.from_event(
                        OrgTaskClaimedEvent(
                            organization_id=manager.organization_id,
                            task_id=f"task-{team_id}",
                            claimed_by_team_id=team_id,
                        )
                    ).model_dump()
                ),
            )
        assert captured == ["team-a", "team-b"]

        await runtime._release_org_subscriber(manager.organization_id, session_id, "team-a")
        await publisher.publish(
            OrgTopic.TASK.build(session_id, manager.organization_id),
            OrgEventMessage.from_event(
                OrgTaskClaimedEvent(
                    organization_id=manager.organization_id,
                    task_id="task-team-b-again",
                    claimed_by_team_id="team-b",
                )
            ),
        )
        assert captured == ["team-a", "team-b", "team-b"]
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_concurrent_org_claim_same_task_single_winner(org_manager):
    manager, _ = org_manager
    assert (
        await manager.create_task(
            task_id="race-task",
            title="Race",
            description="Only one team should claim this.",
            required_capabilities=["analysis"],
            created_by=OrgTaskCreator(
                creator_type="client",
                creator_id="client-1",
                organization_id="org-1",
            ),
        )
    ).ok

    results = await asyncio.gather(
        *[
            manager.claim_task(
                task_id="race-task",
                team_id=f"team-{index}",
            )
            for index in range(10)
        ]
    )
    assert sum(result.ok for result in results) == 1

    task = await manager.get_task("race-task")
    assert task.status == OrgTaskStatus.CLAIMED
    assert task.assignment.team_id is not None


@pytest.mark.asyncio
async def test_claim_and_delegate_use_single_assignment(org_manager):
    manager, _ = org_manager
    await manager.register_leader(team_id="team-a", leader_id="leader-a")
    await manager.register_leader(team_id="team-b", leader_id="leader-b")
    leader = OrgTaskCreator(
        creator_type="team_leader",
        creator_id="leader-a",
        organization_id="org-1",
        team_id="team-a",
    )
    result = await manager.create_task(
        task_id="task-1",
        title="Analyze logs",
        description="Find the root cause.",
        required_capabilities=["analysis"],
        created_by=OrgTaskCreator(
            creator_type="client",
            creator_id="client-1",
            organization_id="org-1",
        ),
    )
    assert result.ok

    claimed = await manager.claim_task(task_id="task-1", team_id="team-a")
    assert claimed.ok
    assert claimed.task.status == OrgTaskStatus.CLAIMED
    assert claimed.task.assignment.assignment_type == OrgAssignmentType.CLAIMED
    assert claimed.task.assignment.team_id == "team-a"
    assert claimed.task.assignment.assigned_by_team_id is None

    await _select_hierarchical_aggregation(manager, root_task_id="task-1")
    child = await manager.create_task(
        task_id="task-1-child",
        parent_task_id="task-1",
        title="Child slice",
        description="Delegatable child.",
        required_capabilities=["analysis"],
        created_by=leader,
    )
    assert child.ok
    assert (await manager.claim_task(task_id="task-1-child", team_id="team-a")).ok

    delegated = await manager.delegate_task(
        task_id="task-1-child",
        from_team_id="team-a",
        to_team_id="team-b",
    )
    assert delegated.ok
    assert delegated.task.status == OrgTaskStatus.DELEGATED
    assert delegated.task.assignment.assignment_type == OrgAssignmentType.DELEGATED
    assert delegated.task.assignment.team_id == "team-b"
    assert delegated.task.assignment.assigned_by_team_id == "team-a"


@pytest.mark.asyncio
async def test_delegate_task_rejects_root_task(org_manager):
    manager, _ = org_manager
    await manager.register_leader(team_id="team-a", leader_id="leader-a")
    await manager.register_leader(team_id="team-b", leader_id="leader-b")
    assert (
        await manager.create_task(
            task_id="root-no-delegate",
            title="Root",
            description="Must stay with claimer.",
            required_capabilities=["analysis"],
            created_by=OrgTaskCreator(
                creator_type="client",
                creator_id="client-1",
                organization_id="org-1",
            ),
        )
    ).ok
    assert (await manager.claim_task(task_id="root-no-delegate", team_id="team-a")).ok

    rejected = await manager.delegate_task(
        task_id="root-no-delegate",
        from_team_id="team-a",
        to_team_id="team-b",
    )
    assert not rejected.ok
    assert "cannot reassign a root task" in rejected.reason
    root = await manager.get_task("root-no-delegate")
    assert root is not None
    assert root.assignment.team_id == "team-a"


@pytest.mark.asyncio
async def test_delegate_task_rejects_non_member_team_id(org_manager):
    manager, _ = org_manager
    await manager.register_leader(team_id="team-a", leader_id="leader-a")
    leader = OrgTaskCreator(
        creator_type="team_leader",
        creator_id="leader-a",
        organization_id="org-1",
        team_id="team-a",
    )
    assert (
        await manager.create_task(
            task_id="task-member-mixup-root",
            title="Root",
            description="Parent for membership mixup.",
            required_capabilities=["analysis"],
            created_by=OrgTaskCreator(
                creator_type="client",
                creator_id="client-1",
                organization_id="org-1",
            ),
        )
    ).ok
    assert (await manager.claim_task(task_id="task-member-mixup-root", team_id="team-a")).ok
    await _select_hierarchical_aggregation(manager, root_task_id="task-member-mixup-root")
    assert (
        await manager.create_task(
            task_id="task-member-mixup",
            parent_task_id="task-member-mixup-root",
            title="Tech slice",
            description="Should stay on an org team.",
            required_capabilities=["analysis"],
            created_by=leader,
        )
    ).ok
    assert (await manager.claim_task(task_id="task-member-mixup", team_id="team-a")).ok

    rejected = await manager.delegate_task(
        task_id="task-member-mixup",
        from_team_id="team-a",
        to_team_id="rust-audit-engineer",
    )
    assert not rejected.ok
    assert "not an organization member team" in rejected.reason
    task = await manager.get_task("task-member-mixup")
    assert task is not None
    assert task.assignment.team_id == "team-a"


@pytest.mark.asyncio
async def test_create_task_rejects_non_member_delegated_to_team_id(org_manager):
    manager, _ = org_manager
    await manager.register_leader(team_id="team-a", leader_id="leader-a")
    rejected = await manager.create_task(
        task_id="task-create-member-mixup",
        title="Tech slice",
        description="Should not assign to a member name.",
        required_capabilities=["analysis"],
        delegated_to_team_id="rust-audit-engineer",
        created_by=OrgTaskCreator(
            creator_type="team_leader",
            creator_id="leader-a",
            organization_id="org-1",
            team_id="team-a",
        ),
    )
    assert not rejected.ok
    assert "not an organization member team" in rejected.reason
    assert await manager.get_task("task-create-member-mixup") is None


@pytest.mark.asyncio
async def test_create_task_inherits_root_task_id_from_parent_chain(org_manager):
    manager, _ = org_manager
    client = OrgTaskCreator(
        creator_type="client",
        creator_id="client-1",
        organization_id="org-1",
    )
    team_a = OrgTaskCreator(
        creator_type="team_leader",
        creator_id="leader-a",
        organization_id="org-1",
        team_id="team-a",
    )
    assert (
        await manager.create_task(
            task_id="root-1",
            title="Root",
            description="Root task.",
            required_capabilities=["analysis"],
            created_by=client,
        )
    ).ok
    assert (await manager.claim_task(task_id="root-1", team_id="team-a")).ok
    await _select_hierarchical_aggregation(manager, root_task_id="root-1")
    assert (
        await manager.create_task(
            task_id="child-1",
            parent_task_id="root-1",
            title="Child",
            description="Child task.",
            required_capabilities=["analysis"],
            created_by=team_a,
        )
    ).ok
    assert (await manager.claim_task(task_id="child-1", team_id="team-a")).ok

    grandchild = await manager.create_task(
        task_id="grandchild-1",
        parent_task_id="child-1",
        title="Grandchild",
        description="Grandchild task.",
        required_capabilities=["analysis"],
        created_by=team_a,
    )
    assert grandchild.ok
    assert grandchild.task.root_task_id == "root-1"


@pytest.mark.asyncio
async def test_create_task_rejects_conflicting_root_task_id(org_manager):
    manager, _ = org_manager
    client = OrgTaskCreator(
        creator_type="client",
        creator_id="client-1",
        organization_id="org-1",
    )
    team_a = OrgTaskCreator(
        creator_type="team_leader",
        creator_id="leader-a",
        organization_id="org-1",
        team_id="team-a",
    )
    assert (
        await manager.create_task(
            task_id="root-1",
            title="Root",
            description="Root task.",
            required_capabilities=["analysis"],
            created_by=client,
        )
    ).ok

    bad_root = await manager.create_task(
        task_id="root-2",
        root_task_id="not-root-2",
        title="Bad root",
        description="Caller passed a mismatched root_task_id.",
        required_capabilities=["analysis"],
        created_by=client,
    )
    assert not bad_root.ok
    assert "root task root_task_id must equal task_id" in bad_root.reason
    assert await manager.get_task("root-2") is None
    assert (await manager.claim_task(task_id="root-1", team_id="team-a")).ok
    await _select_hierarchical_aggregation(manager, root_task_id="root-1")

    assert (
        await manager.create_task(
            task_id="child-1",
            parent_task_id="root-1",
            title="Child",
            description="Child task.",
            required_capabilities=["analysis"],
            created_by=team_a,
        )
    ).ok

    bad_child = await manager.create_task(
        task_id="child-2",
        parent_task_id="root-1",
        root_task_id="other-root",
        title="Bad child",
        description="Caller passed a mismatched root_task_id.",
        required_capabilities=["analysis"],
        created_by=team_a,
    )
    assert not bad_child.ok
    assert "root_task_id must match parent.root_task_id" in bad_child.reason
    assert await manager.get_task("child-2") is None

    matching = await manager.create_task(
        task_id="child-3",
        parent_task_id="root-1",
        root_task_id="root-1",
        title="Matching child",
        description="Explicit root_task_id matches parent.",
        required_capabilities=["analysis"],
        created_by=team_a,
    )
    assert matching.ok
    assert matching.task.root_task_id == "root-1"

    root = await manager.get_task("root-1")
    assert root is not None
    assert root.aggregation is not None
    assert root.aggregation.final_output_task_id == "root-1"


@pytest.mark.asyncio
async def test_create_task_rejects_invalid_parent(org_manager):
    manager, _ = org_manager
    creator = OrgTaskCreator(
        creator_type="client",
        creator_id="client-1",
        organization_id="org-1",
    )
    missing_parent = await manager.create_task(
        task_id="orphan-1",
        parent_task_id="missing-parent",
        title="Orphan",
        description="Parent does not exist.",
        required_capabilities=["analysis"],
        created_by=creator,
    )
    assert not missing_parent.ok
    assert missing_parent.reason == "parent task not found: missing-parent"

    other_org = OrgTaskManager(
        db=manager.db,
        organization_id="org-2",
        messager=manager.messager,
        session_id=manager.session_id,
    )
    assert (
        await other_org.create_task(
            task_id="other-org-parent",
            title="Other org parent",
            description="Belongs to another organization.",
            required_capabilities=["analysis"],
            created_by=OrgTaskCreator(
                creator_type="client",
                creator_id="client-2",
                organization_id="org-2",
            ),
        )
    ).ok

    cross_org = await manager.create_task(
        task_id="cross-org-child",
        parent_task_id="other-org-parent",
        title="Cross org child",
        description="Parent belongs to another organization.",
        required_capabilities=["analysis"],
        created_by=creator,
    )
    assert not cross_org.ok
    assert cross_org.reason == "parent task not found: other-org-parent"


@pytest.mark.asyncio
async def test_only_assigned_team_can_create_child_tasks(org_manager):
    manager, _ = org_manager
    client = OrgTaskCreator(creator_type="client", creator_id="client-1", organization_id="org-1")
    team_a = OrgTaskCreator(
        creator_type="team_leader",
        creator_id="leader-a",
        organization_id="org-1",
        team_id="team-a",
    )
    team_b = OrgTaskCreator(
        creator_type="team_leader",
        creator_id="leader-b",
        organization_id="org-1",
        team_id="team-b",
    )
    assert (
        await manager.create_task(
            task_id="parent-ownership",
            title="Parent",
            description="Owned by team A.",
            required_capabilities=["analysis"],
            created_by=client,
        )
    ).ok
    assert (await manager.claim_task(task_id="parent-ownership", team_id="team-a")).ok
    await _select_hierarchical_aggregation(manager, root_task_id="parent-ownership")

    wrong_team = await manager.create_task(
        task_id="wrong-team-child",
        parent_task_id="parent-ownership",
        title="Wrong owner child",
        description="Team B must not create it.",
        required_capabilities=["analysis"],
        created_by=team_b,
    )
    assert not wrong_team.ok
    assert wrong_team.reason == "only the parent task's assigned team can create child tasks"

    no_team = await manager.create_task(
        task_id="client-child",
        parent_task_id="parent-ownership",
        title="Client child",
        description="Clients must not create child tasks.",
        required_capabilities=["analysis"],
        created_by=client,
    )
    assert not no_team.ok
    assert no_team.reason == "child task must be created by a team"

    assert (await manager.complete_task(task_id="parent-ownership", team_id="team-a")).ok
    terminal_parent = await manager.create_task(
        task_id="terminal-parent-child",
        parent_task_id="parent-ownership",
        title="Late child",
        description="Completed parents must not gain children.",
        required_capabilities=["analysis"],
        created_by=team_a,
    )
    assert not terminal_parent.ok
    assert terminal_parent.reason == "parent task is terminal: parent-ownership"


@pytest.mark.asyncio
async def test_root_task_gets_default_hierarchical_aggregation(org_manager):
    manager, _ = org_manager
    creator = OrgTaskCreator(
        creator_type="team_leader",
        creator_id="leader-a",
        organization_id="org-1",
        team_id="team-a",
    )
    root = await manager.create_task(
        task_id="root-task-1",
        title="Root",
        description="Root task",
        required_capabilities=["analysis"],
        created_by=creator,
    )
    assert (await manager.claim_task(task_id="root-task-1", team_id="team-a")).ok
    unselected_child = await manager.create_task(
        task_id="child-task-1",
        parent_task_id="root-task-1",
        title="Child",
        description="Child task",
        required_capabilities=["analysis"],
        created_by=creator,
    )
    assert not unselected_child.ok
    assert "select aggregation mode" in unselected_child.reason
    await _select_hierarchical_aggregation(manager, root_task_id="root-task-1")
    child = await manager.create_task(
        task_id="child-task-1",
        parent_task_id="root-task-1",
        title="Child",
        description="Child task",
        required_capabilities=["analysis"],
        created_by=creator,
    )
    assert root.ok and root.task is not None
    assert child.ok and child.task is not None
    assert root.task.aggregation is not None
    assert root.task.aggregation.mode == OrgTaskAggregationMode.HIERARCHICAL
    assert root.task.aggregation.final_output_task_id == "root-task-1"
    assert child.task.aggregation is None
    selected_root = await manager.get_task("root-task-1")
    assert selected_root is not None
    assert selected_root.aggregation.mode == OrgTaskAggregationMode.HIERARCHICAL


@pytest.mark.asyncio
async def test_create_task_blank_parent_task_id_is_treated_as_root(org_manager):
    """LLMs often pass parent_task_id=\"\"; that must still create a selectable root."""
    manager, _ = org_manager
    created = await manager.create_task(
        task_id="blank-parent-root",
        parent_task_id="",
        title="Root via blank parent",
        description="Empty parent_task_id must normalize to a real root.",
        required_capabilities=["analysis"],
        created_by=OrgTaskCreator(
            creator_type="team_leader",
            creator_id="leader-a",
            organization_id="org-1",
            team_id="team-a",
        ),
    )
    assert created.ok and created.task is not None
    assert created.task.parent_task_id is None
    assert created.task.aggregation is not None
    assert (await manager.claim_task(task_id="blank-parent-root", team_id="team-a")).ok
    selected = await manager.set_root_aggregation_mode(
        task_id="blank-parent-root",
        team_id="team-a",
        leader_id="leader-a",
        aggregation_mode=OrgTaskAggregationMode.HIERARCHICAL,
    )
    assert selected.ok
    assert selected.task.aggregation.controller_team_id == "team-a"


async def _insert_legacy_blank_parent_root(
    manager: OrgTaskManager,
    *,
    task_id: str,
    team_id: str = "team-a",
    leader_id: str = "leader-a",
    status: str = OrgTaskStatus.CLAIMED.value,
) -> None:
    """Insert a historical dirty root with parent_task_id=\"\" (not NULL)."""
    await manager.initialize()
    now = get_current_time()
    assigned = status in {
        OrgTaskStatus.CLAIMED.value,
        OrgTaskStatus.IN_PROGRESS.value,
        OrgTaskStatus.DELEGATED.value,
    }
    async with manager._write() as session:
        session.add(
            OrgTaskRecord(
                task_id=task_id,
                organization_id=manager.organization_id,
                parent_task_id="",
                root_task_id=task_id,
                creator_type="team_leader",
                creator_id=leader_id,
                creator_team_id=team_id,
                status=status,
                created_at=now,
                updated_at=now,
                title="Legacy blank parent root",
                description="Dirty root stored with empty-string parent_task_id",
                required_capabilities_json='["analysis"]',
                assignment_type=(OrgAssignmentType.CLAIMED.value if assigned else OrgAssignmentType.UNASSIGNED.value),
                assigned_team_id=team_id if assigned else None,
                assigned_by_team_id=team_id if assigned else None,
                assigned_at=now if assigned else None,
                aggregation_json=None,
            )
        )
        await session.commit()


@pytest.mark.asyncio
async def test_legacy_blank_parent_root_is_healed_on_aggregation_select(org_manager):
    """set_root_aggregation_mode must rewrite parent_task_id=\"\" to NULL."""
    manager, _ = org_manager
    await _insert_legacy_blank_parent_root(manager, task_id="legacy-blank-root")
    selected = await manager.set_root_aggregation_mode(
        task_id="legacy-blank-root",
        team_id="team-a",
        leader_id="leader-a",
        aggregation_mode=OrgTaskAggregationMode.SUMMARY_TEAM,
    )
    assert selected.ok
    assert selected.task.parent_task_id is None
    async with manager._write() as session:
        healed = await session.get(OrgTaskRecord, "legacy-blank-root")
        assert healed is not None
        assert healed.parent_task_id is None


@pytest.mark.asyncio
async def test_legacy_blank_parent_root_blocks_parallel_root_via_sql(org_manager):
    """Active-root SQL must see legacy blank-parent rows, not only parent IS NULL."""
    manager, _ = org_manager
    await _insert_legacy_blank_parent_root(
        manager,
        task_id="legacy-active-root",
        status=OrgTaskStatus.IN_PROGRESS.value,
    )
    rejected = await manager.create_task(
        task_id="parallel-root",
        title="Parallel",
        description="Must be blocked by legacy blank-parent active root",
        required_capabilities=["analysis"],
        created_by=OrgTaskCreator(
            creator_type="team_leader",
            creator_id="leader-b",
            organization_id="org-1",
            team_id="team-b",
        ),
    )
    assert not rejected.ok
    assert "parallel root" in rejected.reason
    assert "legacy-active-root" in rejected.reason


@pytest.mark.asyncio
async def test_create_task_accepts_summary_team_aggregation(org_manager):
    manager, _ = org_manager
    created = await manager.create_task(
        task_id="root-summary-enabled",
        title="Root with summary team",
        description="Use the shared Summary Team.",
        required_capabilities=["analysis"],
        aggregation_mode=OrgTaskAggregationMode.SUMMARY_TEAM,
        created_by=OrgTaskCreator(
            creator_type="team_leader",
            creator_id="leader-a",
            organization_id="org-1",
            team_id="team-a",
        ),
    )
    assert created.ok
    assert created.task is not None
    assert created.task.aggregation is not None
    assert created.task.aggregation.mode is OrgTaskAggregationMode.SUMMARY_TEAM


@pytest.mark.asyncio
async def test_generic_task_creation_reserves_summary_task_type(org_manager):
    """Ensure standalone task creation cannot recreate the removed hierarchical summary path."""
    manager, _ = org_manager
    result = await manager.create_task(
        task_id="standalone-summary",
        title="Summary",
        description="Summary",
        task_type="organization.summary",
        required_capabilities=["summary"],
        created_by=OrgTaskCreator(
            creator_type="team_leader",
            creator_id="leader-a",
            organization_id="org-1",
            team_id="team-a",
        ),
    )

    assert not result.ok
    assert "reserved" in result.reason


@pytest.mark.asyncio
async def test_summary_execution_waits_for_accepted_sources_then_completes_root(org_manager):
    """The MVP Summary Task is a root sibling and opens only after source acceptance."""
    manager, _ = org_manager
    await manager.register_leader(team_id="team-a", leader_id="leader-a")
    await manager.register_leader(team_id="team-b", leader_id="leader-b")
    client = OrgTaskCreator(creator_type="client", creator_id="client", organization_id="org-1")
    leader = OrgTaskCreator(
        creator_type="team_leader", creator_id="leader-a", organization_id="org-1", team_id="team-a"
    )
    root = await manager.create_task(
        task_id="summary-root",
        title="Root",
        description="Deliver the accepted presentation with a brief explanation.",
        output_spec={"description": "Preserve the presentation format", "inline_rules": ["Do not add a report"]},
        required_capabilities=["analysis"],
        aggregation_mode=OrgTaskAggregationMode.SUMMARY_TEAM,
        created_by=client,
    )
    assert root.ok
    assert (await manager.claim_task(task_id="summary-root", team_id="team-a")).ok
    await _select_summary_aggregation(manager, root_task_id="summary-root", leader=leader)
    child = await manager.create_task(
        task_id="summary-source",
        parent_task_id="summary-root",
        title="Source",
        description="Source",
        required_capabilities=["analysis"],
        delegated_to_team_id="team-b",
        created_by=leader,
    )
    assert child.ok
    execution = await manager.create_summary_execution(
        root_task_id="summary-root",
        task_id="summary-sibling",
        title="Summary",
        description="Summary",
        source_task_ids=["summary-source"],
        summary_team_id="summary-team",
        created_by=leader,
    )
    assert execution.ok and execution.task is not None
    assert execution.task.parent_task_id is None
    assert execution.task.root_task_id == "summary-root"
    assert execution.task.status is OrgTaskStatus.WAITING_SOURCES
    assert (
        await manager.complete_task(
            task_id="summary-source",
            team_id="team-b",
            output_abstract="Source result",
        )
    ).ok
    assert (
        await manager.review_task(
            task_id="summary-source", reviewer_team_id="team-a", review_status=OrgTaskReviewStatus.ACCEPTED
        )
    ).ok
    blocked_root = await manager.complete_task(task_id="summary-root", team_id="team-a")
    assert not blocked_root.ok
    assert "Summary Task" in blocked_root.reason
    root_before_summary = await manager.get_task("summary-root")
    assert root_before_summary is not None and root_before_summary.status is OrgTaskStatus.IN_PROGRESS
    assert (
        await manager.get_summary_inputs(
            summary_task_id="summary-sibling",
            requester_team_id="team-a",
        )
        is None
    )
    summary_inputs = await manager.get_summary_inputs(
        summary_task_id="summary-sibling",
        requester_team_id="summary-team",
    )
    assert summary_inputs is not None
    assert summary_inputs["root_task_id"] == "summary-root"
    assert summary_inputs["root_task"] == {
        "task_id": "summary-root",
        "title": "Root",
        "description": "Deliver the accepted presentation with a brief explanation.",
        "output_spec": root.task.output_spec.model_dump(),
    }
    assert summary_inputs["source_tasks"][0]["task"]["task_id"] == "summary-source"
    async with manager._write() as session:
        root_row = await session.get(OrgTaskRecord, "summary-root")
        root_row.organization_id = "foreign-org"
        await session.commit()
    assert await manager.get_summary_inputs(
        summary_task_id="summary-sibling", requester_team_id="summary-team",
    ) is None
    async with manager._write() as session:
        root_row = await session.get(OrgTaskRecord, "summary-root")
        root_row.organization_id = "org-1"
        await session.commit()
    ready = await manager.get_task("summary-sibling")
    assert ready is not None and ready.status is OrgTaskStatus.DELEGATED
    reassigned = await manager.delegate_task(
        task_id="summary-sibling",
        from_team_id="summary-team",
        to_team_id="team-a",
    )
    assert not reassigned.ok
    assert "execution binding" in reassigned.reason
    assert (await manager.start_task(task_id="summary-sibling", team_id="summary-team")).ok
    from unittest.mock import AsyncMock

    runtime = OrganizationRuntimeManager(SimpleNamespace())
    runtime._ensure_leader_turn_worker = lambda *_: None
    messages = SimpleNamespace(
        send_leader_message=AsyncMock(return_value=SimpleNamespace(ok=True, data={"message_id": "final-notice"}))
    )
    tool = OrgSummaryCompleteTool(manager, "summary-team", "summary-leader", messages, runtime, "session")
    result = await tool.invoke({
        "summary_task_id": "summary-sibling",
        "output_context": {"description": "Verified final investment report"},
        "output_abstract": "Final report",
    })
    assert result.success
    completed_root = await manager.get_task("summary-root")
    assert completed_root is not None and completed_root.status is OrgTaskStatus.COMPLETED
    assert completed_root.output_context.description == "Verified final investment report"
    completed_summary = await manager.get_task("summary-sibling")
    assert completed_summary.status is OrgTaskStatus.COMPLETED
    assert messages.send_leader_message.call_args.kwargs["to_team_id"] == "team-a"
    delivery = runtime._leader_turn_queues[("session", "team-a")][0]
    assert delivery["_org_relay_source"] == "org_root_delivery"
    assert "directly deliver the verified final report" in delivery["query"]


@pytest.mark.asyncio
async def test_rebinding_running_summary_execution_keeps_running_state(org_manager):
    """A repeated creation request must not reset an active Summary Execution."""
    manager, _ = org_manager
    await manager.register_leader(team_id="team-a", leader_id="leader-a")
    await manager.register_leader(team_id="team-b", leader_id="leader-b")
    client = OrgTaskCreator(creator_type="client", creator_id="client", organization_id="org-1")
    leader = OrgTaskCreator(
        creator_type="team_leader", creator_id="leader-a", organization_id="org-1", team_id="team-a"
    )
    assert (
        await manager.create_task(
            task_id="repeat-root",
            title="Root",
            description="Root",
            required_capabilities=["analysis"],
            aggregation_mode=OrgTaskAggregationMode.SUMMARY_TEAM,
            created_by=client,
        )
    ).ok
    assert (await manager.claim_task(task_id="repeat-root", team_id="team-a")).ok
    await _select_summary_aggregation(manager, root_task_id="repeat-root", leader=leader)
    assert (
        await manager.create_task(
            task_id="repeat-source",
            parent_task_id="repeat-root",
            title="Source",
            description="Source",
            required_capabilities=["analysis"],
            delegated_to_team_id="team-b",
            created_by=leader,
        )
    ).ok
    created = await manager.create_summary_execution(
        root_task_id="repeat-root",
        task_id="repeat-summary",
        title="Summary",
        description="Summary",
        source_task_ids=["repeat-source"],
        summary_team_id="summary-team",
        created_by=leader,
    )
    assert created.ok
    assert (await manager.complete_task(task_id="repeat-source", team_id="team-b", output_abstract="Source result")).ok
    assert (
        await manager.review_task(
            task_id="repeat-source", reviewer_team_id="team-a", review_status=OrgTaskReviewStatus.ACCEPTED
        )
    ).ok

    before = await manager.get_summary_execution(summary_task_id="repeat-summary")
    assert before is not None and before.status == OrgSummaryExecutionStatus.RUNNING.value
    rebound = await manager.bind_summary_execution(summary_task_id="repeat-summary", summary_team_id="summary-team")
    after = await manager.get_summary_execution(summary_task_id="repeat-summary")

    assert rebound.ok
    assert after is not None and after.status == OrgSummaryExecutionStatus.RUNNING.value


@pytest.mark.asyncio
async def test_summary_execution_rejects_stale_summary_task_id(org_manager):
    """A leftover execution must return a tool error before SQLite raises a unique-key error."""
    manager, _ = org_manager
    client = OrgTaskCreator(creator_type="client", creator_id="client", organization_id="org-1")
    leader = OrgTaskCreator(
        creator_type="team_leader", creator_id="leader-a", organization_id="org-1", team_id="team-a"
    )
    assert (
        await manager.create_task(
            task_id="new-root",
            title="Root",
            description="Root",
            required_capabilities=["analysis"],
            aggregation_mode=OrgTaskAggregationMode.SUMMARY_TEAM,
            created_by=client,
        )
    ).ok
    assert (await manager.claim_task(task_id="new-root", team_id="team-a")).ok
    await _select_summary_aggregation(manager, root_task_id="new-root", leader=leader)
    async with manager._write() as session:
        session.add(
            OrgSummaryExecutionRecord(
                execution_id="old-execution",
                organization_id="org-1",
                root_task_id="old-root",
                summary_task_id="reused-summary",
                status=OrgSummaryExecutionStatus.COMPLETED.value,
                created_at=1,
                updated_at=1,
            )
        )
        await session.commit()

    result = await manager.create_summary_execution(
        root_task_id="new-root",
        task_id="reused-summary",
        title="Summary",
        description="Summary",
        source_task_ids=["source-not-created"],
        created_by=leader,
    )

    assert not result.ok
    assert result.reason == "summary task id already used by another execution: reused-summary"


@pytest.mark.asyncio
async def test_dissolve_removes_orphan_summary_rows(org_manager):
    """Organization removal must clear summary rows even when their task rows are already gone."""
    manager, _ = org_manager
    await manager.initialize()
    async with manager._write() as session:
        session.add(
            OrgSummaryExecutionRecord(
                execution_id="old-execution",
                organization_id="org-1",
                root_task_id="old-root",
                summary_task_id="old-summary",
                status=OrgSummaryExecutionStatus.COMPLETED.value,
                created_at=1,
                updated_at=1,
            )
        )
        session.add(
            OrgSummaryTeamRecord(
                organization_id="org-1",
                summary_team_id="old-summary-team",
                leader_id="leader",
                status="READY",
                created_at=1,
                updated_at=1,
            )
        )
        await session.commit()

    deleted = await manager.dissolve_organization()

    assert deleted["summary_executions"] == 1
    assert deleted["summary_teams"] == 1
    assert await manager.get_summary_execution(summary_task_id="old-summary") is None
    assert await manager.get_summary_team() is None


@pytest.mark.asyncio
async def test_hierarchical_root_waits_for_accepted_sources_then_completes(org_manager):
    """A Root Leader can explicitly choose HIERARCHICAL and complete only after source acceptance."""
    manager, _ = org_manager
    await manager.register_leader(team_id="team-a", leader_id="leader-a")
    await manager.register_leader(team_id="team-b", leader_id="leader-b")
    client = OrgTaskCreator(creator_type="client", creator_id="client", organization_id="org-1")
    leader = OrgTaskCreator(
        creator_type="team_leader", creator_id="leader-a", organization_id="org-1", team_id="team-a"
    )
    assert (
        await manager.create_task(
            task_id="hierarchical-root",
            title="Root",
            description="Root",
            required_capabilities=["analysis"],
            created_by=client,
        )
    ).ok
    assert (await manager.claim_task(task_id="hierarchical-root", team_id="team-a")).ok
    selected = await manager.set_root_aggregation_mode(
        task_id="hierarchical-root",
        team_id="team-a",
        leader_id="leader-a",
        aggregation_mode=OrgTaskAggregationMode.HIERARCHICAL,
    )
    assert selected.ok
    assert (await manager.start_task(task_id="hierarchical-root", team_id="team-a")).ok
    assert (
        await manager.create_task(
            task_id="hierarchical-source",
            parent_task_id="hierarchical-root",
            title="Source",
            description="Source",
            required_capabilities=["analysis"],
            delegated_to_team_id="team-b",
            created_by=leader,
        )
    ).ok
    assert (
        await manager.complete_task(
            task_id="hierarchical-source",
            team_id="team-b",
            output_abstract="Source result",
        )
    ).ok
    blocked_root = await manager.complete_task(task_id="hierarchical-root", team_id="team-a")
    assert not blocked_root.ok
    assert "review is not accepted" in blocked_root.reason
    assert (
        await manager.review_task(
            task_id="hierarchical-source",
            reviewer_team_id="team-a",
            review_status=OrgTaskReviewStatus.ACCEPTED,
        )
    ).ok
    assert (
        await manager.complete_task(
            task_id="hierarchical-root",
            team_id="team-a",
            output_context={"description": "Integrated source output."},
            output_abstract="Integrated output",
        )
    ).ok
    root = await manager.get_task("hierarchical-root")
    assert root is not None and root.status is OrgTaskStatus.COMPLETED


@pytest.mark.asyncio
async def test_summary_execution_rebind_reschedules_running_summary(active_organization_runtime):
    """A recovered Summary Team must resume a durable RUNNING Summary Task without an event replay."""
    runtime, agents, session_id = active_organization_runtime
    manager, leader = await _seed_two_team_org(runtime, agents, session_id, "org-summary-recovery")
    assert (
        await manager.create_task(
            task_id="summary-recovery-root",
            title="Root",
            description="Root",
            required_capabilities=["analysis"],
            aggregation_mode=OrgTaskAggregationMode.SUMMARY_TEAM,
            created_by=OrgTaskCreator(
                creator_type="client", creator_id="client", organization_id="org-summary-recovery"
            ),
        )
    ).ok
    assert (await manager.claim_task(task_id="summary-recovery-root", team_id="team-a")).ok
    await _select_summary_aggregation(manager, root_task_id="summary-recovery-root", leader=leader)
    assert (
        await manager.create_task(
            task_id="summary-recovery-source",
            parent_task_id="summary-recovery-root",
            title="Source",
            description="Source",
            required_capabilities=["analysis"],
            delegated_to_team_id="team-b",
            created_by=leader,
        )
    ).ok
    created = await manager.create_summary_execution(
        root_task_id="summary-recovery-root",
        task_id="summary-recovery-task",
        title="Summary",
        description="Summary",
        source_task_ids=["summary-recovery-source"],
        summary_team_id="team-b",
        created_by=leader,
    )
    assert created.ok
    assert (
        await manager.complete_task(
            task_id="summary-recovery-source",
            team_id="team-b",
            output_abstract="Recovered source result",
        )
    ).ok
    assert (
        await manager.review_task(
            task_id="summary-recovery-source",
            reviewer_team_id="team-a",
            review_status=OrgTaskReviewStatus.ACCEPTED,
        )
    ).ok
    execution = await manager.get_summary_execution(summary_task_id="summary-recovery-task")
    assert execution is not None and execution.status == OrgSummaryExecutionStatus.RUNNING.value

    prompts: list[str] = []
    runtime._schedule_leader_turn = lambda **kwargs: prompts.append(kwargs["prompt"])
    process_manager = get_process_org_manager(
        organization_id="org-summary-recovery",
        db=agents["team-b"].team_backend.db,
        messager=agents["team-b"].team_backend.messager,
        session_id=session_id,
    )
    await runtime._resume_summary_executions(
        manager=process_manager,
        team_id="team-b",
        session_id=session_id,
    )

    assert len(prompts) == 1
    assert "Summary Task summary-recovery-task" in prompts[0]
    assert f"execution_id={execution.execution_id}" in prompts[0]


@pytest.mark.asyncio
async def test_summary_execution_rebind_binds_provisioning_execution(active_organization_runtime):
    """A recovered Root Leader must finish binding a SummaryExecution left in PROVISIONING."""
    runtime, agents, session_id = active_organization_runtime
    manager, leader = await _seed_two_team_org(runtime, agents, session_id, "org-summary-provisioning")
    assert (
        await manager.create_task(
            task_id="summary-provisioning-root",
            title="Root",
            description="Root",
            required_capabilities=["analysis"],
            aggregation_mode=OrgTaskAggregationMode.SUMMARY_TEAM,
            created_by=OrgTaskCreator(
                creator_type="client", creator_id="client", organization_id="org-summary-provisioning"
            ),
        )
    ).ok
    assert (await manager.claim_task(task_id="summary-provisioning-root", team_id="team-a")).ok
    await _select_summary_aggregation(manager, root_task_id="summary-provisioning-root", leader=leader)
    assert (
        await manager.create_task(
            task_id="summary-provisioning-source",
            parent_task_id="summary-provisioning-root",
            title="Source",
            description="Source",
            required_capabilities=["analysis"],
            created_by=leader,
        )
    ).ok
    created = await manager.create_summary_execution(
        root_task_id="summary-provisioning-root",
        task_id="summary-provisioning-task",
        title="Summary",
        description="Summary",
        source_task_ids=["summary-provisioning-source"],
        created_by=leader,
    )
    assert created.ok

    async def recover_summary_team(**kwargs):
        """Supply the durable team identity without starting a host harness in this unit test."""
        assert kwargs["root_team_id"] == "team-a"
        return "summary-team", "leader-summary-team"

    runtime.ensure_summary_team = recover_summary_team
    process_manager = get_process_org_manager(
        organization_id="org-summary-provisioning",
        db=agents["team-a"].team_backend.db,
        messager=agents["team-a"].team_backend.messager,
        session_id=session_id,
    )
    await runtime._resume_summary_executions(
        manager=process_manager,
        team_id="team-a",
        session_id=session_id,
    )

    execution = await manager.get_summary_execution(summary_task_id="summary-provisioning-task")
    assert execution is not None
    assert execution.summary_team_id == "summary-team"
    assert execution.status == OrgSummaryExecutionStatus.WAITING_SOURCES.value


@pytest.mark.asyncio
async def test_summary_provision_failure_is_persisted(org_manager):
    """A failed provisioning attempt must leave a durable FAILED Summary Task, not a stranded root."""
    manager, _ = org_manager
    client = OrgTaskCreator(creator_type="client", creator_id="client", organization_id="org-1")
    leader = OrgTaskCreator(
        creator_type="team_leader", creator_id="leader-a", organization_id="org-1", team_id="team-a"
    )
    assert (
        await manager.create_task(
            task_id="failed-summary-root",
            title="Root",
            description="Root",
            required_capabilities=["analysis"],
            aggregation_mode=OrgTaskAggregationMode.SUMMARY_TEAM,
            created_by=client,
        )
    ).ok
    assert (await manager.claim_task(task_id="failed-summary-root", team_id="team-a")).ok
    await _select_summary_aggregation(manager, root_task_id="failed-summary-root", leader=leader)
    assert (
        await manager.create_task(
            task_id="failed-summary-source",
            parent_task_id="failed-summary-root",
            title="Source",
            description="Source",
            required_capabilities=["analysis"],
            created_by=leader,
        )
    ).ok
    created = await manager.create_summary_execution(
        root_task_id="failed-summary-root",
        task_id="failed-summary-task",
        title="Summary",
        description="Summary",
        source_task_ids=["failed-summary-source"],
        created_by=leader,
    )
    assert created.ok
    failed = await manager.fail_summary_execution(
        summary_task_id="failed-summary-task",
        failure_reason="launcher unavailable",
    )
    assert failed.ok and failed.task is not None
    assert failed.task.status is OrgTaskStatus.FAILED
    assert failed.task.failure_code is OrgTaskFailureCode.SUMMARY_PROVISION_FAILED


def test_to_task_normalizes_legacy_terminal_statuses():
    for legacy_status, failure_code in ORG_TASK_LEGACY_STATUS_FAILURE_CODES.items():
        row = OrgTaskRecord(
            task_id=f"task-{legacy_status.lower()}",
            organization_id="org-1",
            parent_task_id=None,
            root_task_id=f"task-{legacy_status.lower()}",
            creator_type="team_leader",
            creator_id="leader-a",
            creator_team_id="team-a",
            status=legacy_status,
            created_at=1,
            updated_at=2,
            title=legacy_status,
            description="Legacy row",
            assignment_type=OrgAssignmentType.UNASSIGNED.value,
        )
        task = OrgTaskManager._to_task(row)
        assert task.status == OrgTaskStatus.FAILED
        assert task.failure_code == failure_code


def test_to_task_tolerates_unknown_failure_code_and_status():
    unknown_code_row = OrgTaskRecord(
        task_id="task-unknown-code",
        organization_id="org-1",
        parent_task_id=None,
        root_task_id="task-unknown-code",
        creator_type="team_leader",
        creator_id="leader-a",
        creator_team_id="team-a",
        status=OrgTaskStatus.FAILED.value,
        created_at=1,
        updated_at=2,
        title="Failed",
        description="Unknown failure code",
        assignment_type=OrgAssignmentType.UNASSIGNED.value,
        failure_code="NOT_A_REAL_CODE",
        failure_reason="legacy writer",
        failed_at=3,
    )
    unknown_code_task = OrgTaskManager._to_task(unknown_code_row)
    assert unknown_code_task.status == OrgTaskStatus.FAILED
    assert unknown_code_task.failure_code is None
    assert unknown_code_task.failure_reason == "legacy writer"

    unknown_status_row = OrgTaskRecord(
        task_id="task-unknown-status",
        organization_id="org-1",
        parent_task_id=None,
        root_task_id="task-unknown-status",
        creator_type="team_leader",
        creator_id="leader-a",
        creator_team_id="team-a",
        status="WEIRD",
        created_at=1,
        updated_at=2,
        title="Weird",
        description="Unknown status",
        assignment_type=OrgAssignmentType.UNASSIGNED.value,
        failure_code=OrgTaskFailureCode.EXECUTION_FAILED.value,
    )
    unknown_status_task = OrgTaskManager._to_task(unknown_status_row)
    assert unknown_status_task.status == OrgTaskStatus.FAILED
    assert unknown_status_task.failure_code == OrgTaskFailureCode.EXECUTION_FAILED


@pytest.mark.asyncio
async def test_start_task_status_guards(org_manager):
    manager, _ = org_manager
    created = await manager.create_task(
        task_id="start-guard-task",
        title="Start guard",
        description="Validate start transitions.",
        required_capabilities=["analysis"],
        created_by=OrgTaskCreator(
            creator_type="client",
            creator_id="client-1",
            organization_id="org-1",
        ),
    )
    assert created.ok

    open_start = await manager.start_task(task_id="start-guard-task", team_id="team-a")
    assert not open_start.ok

    claimed = await manager.claim_task(
        task_id="start-guard-task",
        team_id="team-a",
    )
    assert claimed.ok
    unselected_complete = await manager.complete_task(task_id="start-guard-task", team_id="team-a")
    assert not unselected_complete.ok
    assert "select aggregation mode" in unselected_complete.reason
    await _select_hierarchical_aggregation(manager, root_task_id="start-guard-task", start=False)
    unstarted_complete = await manager.complete_task(task_id="start-guard-task", team_id="team-a")
    assert not unstarted_complete.ok
    assert "must be started" in unstarted_complete.reason

    started = await manager.start_task(task_id="start-guard-task", team_id="team-a")
    assert started.ok
    assert started.task.status == OrgTaskStatus.IN_PROGRESS

    again = await manager.start_task(task_id="start-guard-task", team_id="team-a")
    assert again.ok
    assert again.task.status == OrgTaskStatus.IN_PROGRESS

    completed = await manager.complete_task(task_id="start-guard-task", team_id="team-a")
    assert completed.ok

    restarted = await manager.start_task(task_id="start-guard-task", team_id="team-a")
    assert not restarted.ok
    assert restarted.reason == "task is terminal: start-guard-task"
    assert (await manager.get_task("start-guard-task")).status == OrgTaskStatus.COMPLETED


@pytest.mark.asyncio
async def test_fail_task_sets_failed_with_code_and_reason(org_manager):
    manager, messager = org_manager
    created = await manager.create_task(
        task_id="fail-task-1",
        title="Fail me",
        description="Will fail after claim.",
        required_capabilities=["analysis"],
        created_by=OrgTaskCreator(
            creator_type="client",
            creator_id="client-1",
            organization_id="org-1",
        ),
    )
    assert created.ok
    claimed = await manager.claim_task(task_id="fail-task-1", team_id="team-a")
    assert claimed.ok

    failed = await manager.fail_task(
        task_id="fail-task-1",
        team_id="team-a",
        failure_code=OrgTaskFailureCode.EXECUTION_FAILED,
        failure_reason="worker crashed",
        output_context={"description": "partial notes"},
    )
    assert failed.ok
    assert failed.task.status == OrgTaskStatus.FAILED
    assert failed.task.failure_code == OrgTaskFailureCode.EXECUTION_FAILED
    assert failed.task.failure_reason == "worker crashed"
    assert failed.task.failed_at is not None
    assert failed.task.output_context.description == "partial notes"

    events = [m for _, m in messager.published if m.event_type == OrgEvent.TASK_FAILED]
    assert events
    assert events[-1].payload["task_id"] == "fail-task-1"
    assert events[-1].payload["failure_code"] == OrgTaskFailureCode.EXECUTION_FAILED.value

    pending = await manager.list_pending_reviews(team_id="team-a")
    assert pending == []


@pytest.mark.asyncio
async def test_fail_task_rejects_terminal_and_unassigned(org_manager):
    manager, _ = org_manager
    created = await manager.create_task(
        task_id="fail-guard-task",
        title="Fail guard",
        description="Validate fail transitions.",
        required_capabilities=["analysis"],
        created_by=OrgTaskCreator(
            creator_type="client",
            creator_id="client-1",
            organization_id="org-1",
        ),
    )
    assert created.ok

    open_fail = await manager.fail_task(
        task_id="fail-guard-task",
        team_id="team-a",
        failure_code=OrgTaskFailureCode.EXECUTION_FAILED,
        failure_reason="too early",
    )
    assert not open_fail.ok

    claimed = await manager.claim_task(
        task_id="fail-guard-task",
        team_id="team-a",
    )
    assert claimed.ok

    wrong_team = await manager.fail_task(
        task_id="fail-guard-task",
        team_id="team-b",
        failure_code=OrgTaskFailureCode.EXECUTION_FAILED,
        failure_reason="wrong team",
    )
    assert not wrong_team.ok

    missing_reason = await manager.fail_task(
        task_id="fail-guard-task",
        team_id="team-a",
        failure_code=OrgTaskFailureCode.EXECUTION_FAILED,
        failure_reason="  ",
    )
    assert not missing_reason.ok

    failed = await manager.fail_task(
        task_id="fail-guard-task",
        team_id="team-a",
        failure_code=OrgTaskFailureCode.EXECUTION_FAILED,
        failure_reason="blocked",
    )
    assert failed.ok

    again = await manager.fail_task(
        task_id="fail-guard-task",
        team_id="team-a",
        failure_code=OrgTaskFailureCode.EXECUTION_FAILED,
        failure_reason="again",
    )
    assert not again.ok
    assert again.reason == "task is terminal: fail-guard-task"


@pytest.mark.asyncio
async def test_org_update_task_failed_action(org_manager):
    manager, _ = org_manager
    created = await manager.create_task(
        task_id="tool-fail-1",
        title="Tool fail",
        description="Fail via tool.",
        required_capabilities=["analysis"],
        created_by=OrgTaskCreator(
            creator_type="client",
            creator_id="client-1",
            organization_id="org-1",
        ),
    )
    assert created.ok
    claimed = await manager.claim_task(task_id="tool-fail-1", team_id="team-a")
    assert claimed.ok

    tool = OrgUpdateTaskTool(manager, team_id="team-a", leader_id="leader-a")
    fail_props = tool.card.input_params["properties"]
    assert fail_props["failure_code"]["enum"] == [OrgTaskFailureCode.EXECUTION_FAILED.value]
    assert "action=failed" in fail_props["failure_reason"]["description"]

    result = await tool.invoke(
        {
            "action": "failed",
            "task_id": "tool-fail-1",
            "failure_code": OrgTaskFailureCode.EXECUTION_FAILED.value,
            "failure_reason": "blocked by dependency",
        }
    )
    assert result.success
    assert result.data["status"] == OrgTaskStatus.FAILED
    assert result.data["failure_code"] == OrgTaskFailureCode.EXECUTION_FAILED

    missing = await tool.invoke({"action": "failed", "task_id": "tool-fail-1"})
    assert not missing.success


@pytest.mark.asyncio
async def test_start_task_allows_delegated_task(org_manager):
    manager, _ = org_manager
    await manager.register_leader(team_id="team-a", leader_id="leader-a")
    await manager.register_leader(team_id="team-b", leader_id="leader-b")
    created = await manager.create_task(
        task_id="delegated-start-task",
        title="Delegated start",
        description="Delegated tasks can be started.",
        required_capabilities=["analysis"],
        delegated_to_team_id="team-b",
        created_by=OrgTaskCreator(
            creator_type="client",
            creator_id="client-1",
            organization_id="org-1",
            team_id="team-a",
        ),
    )
    assert created.ok

    started = await manager.start_task(task_id="delegated-start-task", team_id="team-b")
    assert started.ok
    assert started.task.status == OrgTaskStatus.IN_PROGRESS


@pytest.mark.asyncio
async def test_org_tasks_require_non_empty_capabilities(org_manager):
    manager, _ = org_manager
    created = await manager.create_task(
        task_id="empty-capabilities",
        title="Invalid task",
        description="This must be rejected.",
        required_capabilities=["", "  "],
        created_by=OrgTaskCreator(
            creator_type="client",
            creator_id="client-1",
            organization_id="org-1",
        ),
    )
    assert not created.ok
    assert "required_capabilities" in created.reason
    assert await manager.get_task("empty-capabilities") is None

    tool = OrgCreateTaskTool(manager, team_id="team-a", leader_id="leader-a")
    rejected = await tool.invoke(
        {
            "title": "Another invalid task",
            "description": "This must also be rejected.",
            "required_capabilities": [],
        }
    )
    assert not rejected.success
    assert "required_capabilities" in rejected.error


@pytest.mark.asyncio
async def test_root_leader_selects_aggregation_mode_through_update_task_tool(org_manager):
    """Root aggregation is selected after claim through the existing task-update tool."""
    manager, _ = org_manager
    create_tool = OrgCreateTaskTool(manager, team_id="team-a", leader_id="leader-a")
    assert "aggregation_mode" not in create_tool.card.input_params["properties"]
    assert "root_task_id" not in create_tool.card.input_params["properties"]

    created = await create_tool.invoke(
        {
            "task_id": "tool-root-agg",
            "title": "Root via tool",
            "description": "The claimed leader will select aggregation.",
            "required_capabilities": ["analysis"],
        }
    )
    assert created.success
    assert created.data["aggregation_mode"] == OrgTaskAggregationMode.HIERARCHICAL
    assert (await manager.claim_task(task_id="tool-root-agg", team_id="team-a")).ok

    unauthorized = await OrgUpdateTaskTool(manager, team_id="team-b", leader_id="leader-b").invoke(
        {
            "action": "set_aggregation_mode",
            "task_id": "tool-root-agg",
            "aggregation_mode": OrgTaskAggregationMode.SUMMARY_TEAM.value,
        }
    )
    assert not unauthorized.success
    assert "has not claimed" in unauthorized.error

    update_tool = OrgUpdateTaskTool(manager, team_id="team-a", leader_id="leader-a")
    selected = await update_tool.invoke(
        {
            "action": "set_aggregation_mode",
            "task_id": "tool-root-agg",
            "aggregation_mode": OrgTaskAggregationMode.SUMMARY_TEAM.value,
        }
    )
    assert selected.success
    assert selected.data["aggregation_mode"] == OrgTaskAggregationMode.SUMMARY_TEAM

    concurrent = await manager.create_task(
        task_id="tool-second-root",
        title="Second root",
        description="Must not use Summary Team concurrently.",
        required_capabilities=["analysis"],
        created_by=OrgTaskCreator(
            creator_type="team_leader", creator_id="leader-b", organization_id="org-1", team_id="team-b"
        ),
    )
    assert not concurrent.ok
    assert "cannot create a parallel root" in concurrent.reason

    switched = await update_tool.invoke(
        {
            "action": "set_aggregation_mode",
            "task_id": "tool-root-agg",
            "aggregation_mode": OrgTaskAggregationMode.HIERARCHICAL.value,
        }
    )
    assert not switched.success
    assert "already selected" in switched.error


@pytest.mark.asyncio
async def test_root_leader_can_select_after_start_and_cannot_change_after_decomposition(org_manager):
    """A Root Leader may choose after starting, but an existing choice remains immutable."""
    manager, _ = org_manager
    creator = OrgTaskCreator(
        creator_type="team_leader", creator_id="leader-a", organization_id="org-1", team_id="team-a"
    )
    assert (
        await manager.create_task(
            task_id="started-root",
            title="Started root",
            description="Choose mode before decomposition.",
            required_capabilities=["analysis"],
            created_by=creator,
        )
    ).ok
    assert (await manager.claim_task(task_id="started-root", team_id="team-a")).ok
    assert (await manager.start_task(task_id="started-root", team_id="team-a")).ok
    selected = await manager.set_root_aggregation_mode(
        task_id="started-root",
        team_id="team-a",
        leader_id="leader-a",
        aggregation_mode=OrgTaskAggregationMode.SUMMARY_TEAM,
    )
    assert selected.ok

    assert (
        await manager.fail_task(
            task_id="started-root",
            team_id="team-a",
            failure_code=OrgTaskFailureCode.EXECUTION_FAILED,
            failure_reason="end this root before testing another",
        )
    ).ok

    assert (
        await manager.create_task(
            task_id="decomposed-root",
            title="Decomposed root",
            description="This root has already started decomposition.",
            required_capabilities=["analysis"],
            created_by=creator,
        )
    ).ok
    assert (await manager.claim_task(task_id="decomposed-root", team_id="team-a")).ok
    assert (await manager.start_task(task_id="decomposed-root", team_id="team-a")).ok
    await _select_hierarchical_aggregation(manager, root_task_id="decomposed-root")
    assert (
        await manager.create_task(
            task_id="decomposed-child",
            parent_task_id="decomposed-root",
            title="Child",
            description="Child work.",
            required_capabilities=["analysis"],
            created_by=creator,
        )
    ).ok
    rejected = await manager.set_root_aggregation_mode(
        task_id="decomposed-root",
        team_id="team-a",
        leader_id="leader-a",
        aggregation_mode=OrgTaskAggregationMode.SUMMARY_TEAM,
    )
    assert not rejected.ok
    assert "already selected" in rejected.reason


@pytest.mark.asyncio
async def test_completed_event_points_to_db_result(org_manager):
    manager, messager = org_manager
    await manager.create_task(
        task_id="task-2",
        title="Patch bug",
        description="Apply the fix.",
        required_capabilities=["patching"],
        created_by=OrgTaskCreator(
            creator_type="client",
            creator_id="client-1",
            organization_id="org-1",
        ),
    )
    await manager.claim_task(task_id="task-2", team_id="team-a")
    await _select_hierarchical_aggregation(manager, root_task_id="task-2")
    completed = await manager.complete_task(
        task_id="task-2",
        team_id="team-a",
        output_context={"result_uri": "https://example.com/result.json", "result_type": "report"},
        output_abstract="Fixed by updating config.",
    )
    assert completed.ok

    completed_events = [m for _, m in messager.published if m.event_type == OrgEvent.TASK_COMPLETED]
    assert completed_events
    payload = completed_events[-1].payload
    assert payload["task_id"] == "task-2"
    assert "output_abstract" not in payload
    assert "result_uri" not in payload

    task = await manager.get_task("task-2")
    assert task.output_abstract == "Fixed by updating config."
    assert task.output_context.result_uri == "https://example.com/result.json"


@pytest.mark.asyncio
async def test_org_send_leader_message_tool_delivers_via_transport(org_manager):
    from openjiuwen.agent_teams.organization.message_service import OrgMessageService
    from openjiuwen.agent_teams.organization.tools import OrgSendLeaderMessageTool

    manager, messager = org_manager
    message_service = OrgMessageService(
        db=manager.db,
        organization_id=manager.organization_id,
        session_id=manager.session_id,
        messager=messager,
        db_context=manager.db_context,
    )
    await manager.register_leader(team_id="team-a", leader_id="leader-a")
    await manager.register_leader(team_id="team-b", leader_id="leader-b")
    tool = OrgSendLeaderMessageTool(manager, "team-a", "leader-a", message_service=message_service)
    output = await tool.invoke(
        {
            "content": "Please take the API compatibility slice.",
            "to_team_id": "team-b",
        }
    )
    assert output.success
    assert output.data["delivered_to"] == ["team-b"]

    message_events = [m for _, m in messager.published if m.event_type == OrgEvent.LEADER_MESSAGE]
    assert message_events
    payload = message_events[-1].payload
    assert payload["message_id"] == output.data["message_id"]
    assert "content" not in payload

    messages = await message_service.list_leader_messages(team_id="team-b")
    assert messages[0]["content"] == "Please take the API compatibility slice."


@pytest.mark.asyncio
async def test_publish_leader_message_event_skips_team_inbox_delivery(org_manager):
    manager, messager = org_manager
    await manager.publish_event(
        OrgLeaderMessageEvent(
            organization_id="org-1",
            team_id="team-a",
            message_id="msg-inbox-skip",
            from_team_id="team-a",
            to_team_id="team-b",
        ),
        team_inbox_id="team-b",
    )

    inbox_topics = [
        topic
        for topic, message in messager.published
        if message.event_type == OrgEvent.LEADER_MESSAGE
        and topic == OrgTopic.TEAM_INBOX.build("session-1", "org-1", "team-b")
    ]
    assert not inbox_topics

    leader_topics = [
        topic
        for topic, message in messager.published
        if message.event_type == OrgEvent.LEADER_MESSAGE and topic == OrgTopic.LEADER.build("session-1", "org-1")
    ]
    assert leader_topics

    await manager.publish_event(
        OrgTaskDelegatedEvent(
            organization_id="org-1",
            team_id="team-a",
            task_id="task-delegated",
            delegated_by_team_id="team-a",
            delegated_to_team_id="team-b",
        ),
        team_inbox_id="team-b",
    )
    delegated_inbox_topics = [
        topic
        for topic, message in messager.published
        if message.event_type == OrgEvent.TASK_DELEGATED
        and topic == OrgTopic.TEAM_INBOX.build("session-1", "org-1", "team-b")
    ]
    assert delegated_inbox_topics


@pytest.mark.asyncio
async def test_leader_message_inbox_event_wakes_target_leader(active_organization_runtime):
    runtime, agents, session_id = active_organization_runtime
    await runtime.create_organization(
        organization_id="org-leader-message",
        owner_team_id="team-a",
        session_id=session_id,
    )
    await runtime.invite_team(
        organization_id="org-leader-message",
        inviter_team_id="team-a",
        target_team_id="team-b",
        session_id=session_id,
    )

    turns = []

    async def run_organization_turn(**kwargs):
        turns.append(kwargs)
        return True

    runtime._team_runtime_manager.run_organization_turn = run_organization_turn
    inbox_topic = OrgTopic.TEAM_INBOX.build(session_id, "org-leader-message", "team-b")
    handler = next(
        handler for topic, handler in agents["team-b"].team_backend.messager.subscriptions if topic == inbox_topic
    )
    sent = await agents["team-a"].team_backend.org_message_service.send_leader_message(
        from_team_id="team-a",
        from_leader_id="leader-team-a",
        to_team_id="team-b",
        content="Please confirm the API contract.",
    )
    message_id = sent.data["message_id"]
    await handler(
        OrgEventMessage(
            event_type=OrgEvent.LEADER_MESSAGE,
            payload={
                "message_id": message_id,
                "organization_id": "org-leader-message",
                "from_team_id": "team-a",
                "to_team_id": "team-b",
            },
            sender_id="team-a",
        )
    )
    await asyncio.sleep(0)

    assert turns[0]["team_name"] == "team-b"
    assert turns[0]["session_id"] == session_id
    assert message_id in turns[0]["inputs"]["query"]
    assert "org_get_leader_message" in turns[0]["inputs"]["query"]
    assert "org_ack_leader_message" in turns[0]["inputs"]["query"]


@pytest.mark.asyncio
async def test_failed_leader_message_turn_can_retry_and_ack_stops_wake(active_organization_runtime):
    runtime, agents, session_id = active_organization_runtime
    await runtime.create_organization(
        organization_id="org-message-dedup",
        owner_team_id="team-a",
        session_id=session_id,
    )
    await runtime.invite_team(
        organization_id="org-message-dedup",
        inviter_team_id="team-a",
        target_team_id="team-b",
        session_id=session_id,
    )
    turns = []
    first_turn_started = asyncio.Event()
    release_first_turn = asyncio.Event()

    async def run_organization_turn(**kwargs):
        turns.append(kwargs)
        if len(turns) == 1:
            first_turn_started.set()
            await release_first_turn.wait()
            return False
        return len(turns) > 1

    runtime._team_runtime_manager.run_organization_turn = run_organization_turn
    sent = await agents["team-a"].team_backend.org_message_service.send_leader_message(
        from_team_id="team-a",
        from_leader_id="leader-team-a",
        to_team_id="team-b",
        content="deduplicate me",
    )
    message_id = sent.data["message_id"]
    inbox_topic = OrgTopic.TEAM_INBOX.build(session_id, "org-message-dedup", "team-b")
    handler = next(
        handler for topic, handler in agents["team-b"].team_backend.messager.subscriptions if topic == inbox_topic
    )
    event = OrgEventMessage(
        event_type=OrgEvent.LEADER_MESSAGE,
        payload={"message_id": message_id, "from_team_id": "team-a", "to_team_id": "team-b"},
        sender_id="team-a",
    )

    await handler(event)
    first_turn = runtime._leader_turn_workers[(session_id, "team-b")]
    await first_turn_started.wait()
    await handler(event)
    assert len(turns) == 1

    release_first_turn.set()
    await first_turn
    await handler(event)
    await runtime._leader_turn_workers[(session_id, "team-b")]
    assert len(turns) == 2

    await agents["team-b"].team_backend.org_message_service.ack_leader_message(
        message_id=message_id,
        team_id="team-b",
        leader_id="leader-team-b",
    )
    await handler(event)
    await asyncio.sleep(0)
    assert len(turns) == 2


@pytest.mark.asyncio
async def test_rebind_recovers_unacknowledged_leader_message(active_organization_runtime):
    runtime, agents, session_id = active_organization_runtime
    await runtime.create_organization(
        organization_id="org-message-recovery",
        owner_team_id="team-a",
        session_id=session_id,
    )
    await runtime.invite_team(
        organization_id="org-message-recovery",
        inviter_team_id="team-a",
        target_team_id="team-b",
        session_id=session_id,
    )
    sent = await agents["team-a"].team_backend.org_message_service.send_leader_message(
        from_team_id="team-a",
        from_leader_id="leader-team-a",
        to_team_id="team-b",
        content="recover me",
    )
    turns = []

    async def run_organization_turn(**kwargs):
        turns.append(kwargs)
        return True

    runtime._team_runtime_manager.run_organization_turn = run_organization_turn
    assert await runtime.ensure_team_binding(
        team_id="team-b",
        session_id=session_id,
        agent=agents["team-b"],
    )
    await asyncio.sleep(0)

    assert len(turns) == 1
    assert sent.data["message_id"] in turns[0]["inputs"]["query"]


@pytest.mark.asyncio
async def test_organization_events_are_persisted_for_activity_views(org_manager):
    manager, _ = org_manager
    await manager.create_task(
        task_id="activity-task",
        title="Persist activity",
        description="Create an activity record.",
        required_capabilities=["analysis"],
        created_by=OrgTaskCreator(
            creator_type="client",
            creator_id="client-1",
            organization_id="org-1",
        ),
    )
    await manager.claim_task(task_id="activity-task", team_id="team-a")

    assert manager.db.session_local is not None
    async with manager.db.session_local() as session:
        rows = (
            await session.execute(
                select(OrgTaskEventRecord.event_type, OrgTaskEventRecord.task_id).where(
                    OrgTaskEventRecord.organization_id == "org-1"
                )
            )
        ).all()
    assert (OrgEvent.TASK_CREATED, "activity-task") in rows
    assert (OrgEvent.TASK_CLAIMED, "activity-task") in rows


@pytest.mark.asyncio
async def test_org_review_task_rejects_invalid_review_status(org_manager):
    manager, _ = org_manager
    tool = OrgReviewTaskTool(manager=manager, team_id="team-a", leader_id="leader-a")
    result = await tool.invoke({"task_id": "child-1", "review_status": "accepted"})
    assert not result.success
    assert result.error == "invalid review_status: 'accepted'"


@pytest.mark.asyncio
async def test_child_task_completion_creates_pending_review(org_manager):
    manager, messager = org_manager
    await manager.create_task(
        task_id="parent-1",
        title="Build report",
        description="Create the final report.",
        required_capabilities=["reporting"],
        created_by=OrgTaskCreator(
            creator_type="client",
            creator_id="client-1",
            organization_id="org-1",
        ),
    )
    await manager.claim_task(task_id="parent-1", team_id="team-a")
    await _select_hierarchical_aggregation(manager, root_task_id="parent-1")
    child = await manager.create_task(
        task_id="child-1",
        parent_task_id="parent-1",
        title="Analyze risk",
        description="Risk analysis slice.",
        required_capabilities=["risk-analysis"],
        created_by=OrgTaskCreator(
            creator_type="team_leader",
            creator_id="leader-a",
            organization_id="org-1",
            team_id="team-a",
        ),
    )
    assert child.ok
    await manager.claim_task(task_id="child-1", team_id="team-b")

    blocked_parent = await manager.complete_task(task_id="parent-1", team_id="team-a")
    assert not blocked_parent.ok
    assert "child task is not completed" in blocked_parent.reason

    completed_child = await manager.complete_task(
        task_id="child-1",
        team_id="team-b",
        output_abstract="Risk is manageable.",
    )
    assert completed_child.ok

    review = await manager.get_task_review("child-1")
    assert review.review_status == OrgTaskReviewStatus.PENDING
    assert review.reviewer_team_id == "team-a"
    pending = await manager.list_pending_reviews(team_id="team-a")
    assert pending[0]["task"]["task_id"] == "child-1"

    wrong_reviewer = await manager.review_task(
        task_id="child-1",
        reviewer_team_id="team-c",
        review_status=OrgTaskReviewStatus.ACCEPTED,
    )
    assert not wrong_reviewer.ok

    accepted = await manager.review_task(
        task_id="child-1",
        reviewer_team_id="team-a",
        review_status=OrgTaskReviewStatus.ACCEPTED,
        verdict="Good enough for parent report.",
    )
    assert accepted.ok
    assert await manager.can_complete_parent_task(parent_task_id="parent-1", team_id="team-a")

    reaccept = await manager.review_task(
        task_id="child-1",
        reviewer_team_id="team-a",
        review_status=OrgTaskReviewStatus.REJECTED,
        verdict="Changed mind",
    )
    assert not reaccept.ok
    assert "final (ACCEPTED)" in reaccept.reason

    completed_parent = await manager.complete_task(task_id="parent-1", team_id="team-a")
    assert completed_parent.ok

    requested_events = [m for _, m in messager.published if m.event_type == OrgEvent.TASK_REVIEW_REQUESTED]
    reviewed_events = [m for _, m in messager.published if m.event_type == OrgEvent.TASK_REVIEWED]
    assert requested_events[-1].payload["task_id"] == "child-1"
    assert reviewed_events[-1].payload["review_status"] == OrgTaskReviewStatus.ACCEPTED.value


@pytest.mark.asyncio
async def test_child_review_requires_a_usable_aggregation_output(org_manager):
    """Keep an empty child non-terminal so it can be completed with usable output."""
    manager, _ = org_manager
    await _seed_org1_parent_child(manager, parent_id="parent-output", child_id="child-output")
    empty = await manager.complete_task(task_id="child-output", team_id="team-b")
    assert not empty.ok
    assert "needs output_context.description, result_uri, or output_abstract" in empty.reason
    assert (await manager.get_task("child-output")).status == OrgTaskStatus.CLAIMED
    assert (await manager.complete_task(task_id="child-output", team_id="team-b", output_abstract="Usable result")).ok

    accepted = await manager.review_task(
        task_id="child-output",
        reviewer_team_id="team-a",
        review_status=OrgTaskReviewStatus.ACCEPTED,
    )

    assert accepted.ok


@pytest.mark.asyncio
async def test_view_child_tasks_includes_latest_review_summary(org_manager):
    manager, _ = org_manager
    parent_creator = OrgTaskCreator(
        creator_type="client",
        creator_id="client-1",
        organization_id="org-1",
    )
    leader_creator = OrgTaskCreator(
        creator_type="team_leader",
        creator_id="leader-a",
        organization_id="org-1",
        team_id="team-a",
    )
    await manager.create_task(
        task_id="parent-view",
        title="Parent",
        description="Parent",
        required_capabilities=["coordination"],
        created_by=parent_creator,
    )
    await manager.claim_task(task_id="parent-view", team_id="team-a")
    await _select_hierarchical_aggregation(manager, root_task_id="parent-view")
    await manager.create_task(
        task_id="child-open",
        parent_task_id="parent-view",
        title="Still open",
        description="No review yet",
        required_capabilities=["analysis"],
        created_by=leader_creator,
    )
    await manager.create_task(
        task_id="child-done",
        parent_task_id="parent-view",
        title="Completed child",
        description="Will be reviewed",
        required_capabilities=["analysis"],
        created_by=leader_creator,
    )
    await manager.claim_task(task_id="child-done", team_id="team-b")
    assert (
        await manager.complete_task(
            task_id="child-done",
            team_id="team-b",
            output_context={"description": "Evidence supports the risk assessment."},
            output_abstract="Risk assessment completed.",
        )
    ).ok

    views = await manager.list_child_task_views(parent_task_id="parent-view", creator_team_id="team-a")
    by_id = {item["task_id"]: item for item in views}
    assert by_id["child-open"]["review"] is None
    assert by_id["child-done"]["review"]["review_status"] == OrgTaskReviewStatus.PENDING.value
    assert "assignment" in by_id["child-done"]
    assert by_id["child-done"]["output_context"]["description"].startswith("Evidence supports")
    assert by_id["child-done"]["output_abstract"] == "Risk assessment completed."

    assert (
        await manager.review_task(
            task_id="child-done",
            reviewer_team_id="team-a",
            review_status=OrgTaskReviewStatus.REJECTED,
            verdict="Needs more evidence for the risk claim.",
            required_changes=["Add citations"],
        )
    ).ok

    await manager.create_task(
        task_id="child-fix",
        parent_task_id="parent-view",
        title="Repair",
        description="Repair rejected child",
        required_capabilities=["analysis"],
        repairs_task_id="child-done",
        created_by=leader_creator,
    )

    tool = OrgViewChildTasksTool(manager, team_id="team-a", leader_id="leader-a")
    result = await tool.invoke({"parent_task_id": "parent-view"})
    assert result.success
    by_id = {item["task_id"]: item for item in result.data["tasks"]}
    assert by_id["child-done"]["review"]["review_status"] == OrgTaskReviewStatus.REJECTED.value
    assert by_id["child-done"]["review"]["verdict"].startswith("Needs more evidence")
    assert by_id["child-done"]["review"]["required_changes"] == ["Add citations"]
    assert by_id["child-fix"]["review"] is None
    assert by_id["child-fix"]["repairs_task_id"] == "child-done"


@pytest.mark.asyncio
async def test_create_task_repairs_task_id_validation(org_manager):
    manager, _ = org_manager
    creator = OrgTaskCreator(
        creator_type="team_leader",
        creator_id="leader-a",
        organization_id="org-1",
        team_id="team-a",
    )
    await manager.create_task(
        task_id="parent-repair-val",
        title="Parent",
        description="Parent",
        required_capabilities=["coordination"],
        created_by=OrgTaskCreator(
            creator_type="client",
            creator_id="client-1",
            organization_id="org-1",
        ),
    )
    await manager.claim_task(task_id="parent-repair-val", team_id="team-a")
    await _select_hierarchical_aggregation(manager, root_task_id="parent-repair-val")
    await manager.create_task(
        task_id="child-orig",
        parent_task_id="parent-repair-val",
        title="Original",
        description="Original child",
        required_capabilities=["analysis"],
        created_by=creator,
    )
    await manager.create_task(
        task_id="other-parent",
        parent_task_id="parent-repair-val",
        title="Other parent",
        description="Other",
        required_capabilities=["coordination"],
        created_by=creator,
    )
    assert (await manager.claim_task(task_id="other-parent", team_id="team-a")).ok
    assert (await manager.start_task(task_id="other-parent", team_id="team-a")).ok
    await manager.create_task(
        task_id="other-child",
        parent_task_id="other-parent",
        title="Other child",
        description="Sibling under another parent",
        required_capabilities=["analysis"],
        created_by=creator,
    )

    missing_parent = await manager.create_task(
        task_id="repair-root",
        title="Repair as root",
        description="Must be a child",
        required_capabilities=["analysis"],
        repairs_task_id="child-orig",
        created_by=creator,
    )
    assert not missing_parent.ok
    assert "parent_task_id" in missing_parent.reason

    missing_target = await manager.create_task(
        task_id="repair-missing",
        parent_task_id="parent-repair-val",
        title="Repair missing",
        description="Target missing",
        required_capabilities=["analysis"],
        repairs_task_id="does-not-exist",
        created_by=creator,
    )
    assert not missing_target.ok
    assert "not found" in missing_target.reason

    cross_parent = await manager.create_task(
        task_id="repair-cross",
        parent_task_id="parent-repair-val",
        title="Repair cross",
        description="Wrong parent lineage",
        required_capabilities=["analysis"],
        repairs_task_id="other-child",
        created_by=creator,
    )
    assert not cross_parent.ok
    assert "same parent_task_id" in cross_parent.reason

    not_yet_failed = await manager.create_task(
        task_id="repair-too-early",
        parent_task_id="parent-repair-val",
        title="Repair too early",
        description="Original still open",
        required_capabilities=["analysis"],
        repairs_task_id="child-orig",
        created_by=creator,
    )
    assert not not_yet_failed.ok
    assert "FAILED" in not_yet_failed.reason or "REJECTED" in not_yet_failed.reason

    await manager.claim_task(task_id="child-orig", team_id="team-b")
    assert (
        await manager.fail_task(
            task_id="child-orig",
            team_id="team-b",
            failure_code=OrgTaskFailureCode.EXECUTION_FAILED,
            failure_reason="broken",
        )
    ).ok

    ok = await manager.create_task(
        task_id="repair-ok",
        parent_task_id="parent-repair-val",
        title="Repair ok",
        description="Valid sibling repair",
        required_capabilities=["analysis"],
        repairs_task_id="child-orig",
        created_by=creator,
    )
    assert ok.ok
    assert ok.task.metadata["repairs_task_id"] == "child-orig"

    repair_of_repair = await manager.create_task(
        task_id="repair-of-repair",
        parent_task_id="parent-repair-val",
        title="Illegal nested repair",
        description="Must target original only",
        required_capabilities=["analysis"],
        repairs_task_id="repair-ok",
        created_by=creator,
    )
    assert not repair_of_repair.ok
    assert "original sibling" in repair_of_repair.reason

    # Metadata alone is not an entry point; the key is stripped unless passed as repairs_task_id.
    via_metadata = await manager.create_task(
        task_id="repair-meta",
        parent_task_id="parent-repair-val",
        title="Repair via metadata",
        description="Metadata-only repairs_task_id is ignored",
        required_capabilities=["analysis"],
        metadata={"repairs_task_id": "child-orig", "note": "keep"},
        created_by=creator,
    )
    assert via_metadata.ok
    assert "repairs_task_id" not in via_metadata.task.metadata
    assert via_metadata.task.metadata.get("note") == "keep"

    tool = OrgCreateTaskTool(manager, team_id="team-a", leader_id="leader-a")
    # First repair is still active, so a second create via the tool must be rejected.
    tool_blocked = await tool.invoke(
        {
            "task_id": "repair-tool",
            "parent_task_id": "parent-repair-val",
            "title": "Repair via tool",
            "description": "Tool exposes repairs_task_id",
            "required_capabilities": ["analysis"],
            "repairs_task_id": "child-orig",
        }
    )
    assert not tool_blocked.success
    assert "already has an active repair" in (tool_blocked.error or "")

    await manager.claim_task(task_id="repair-ok", team_id="team-b")
    assert (
        await manager.fail_task(
            task_id="repair-ok",
            team_id="team-b",
            failure_code=OrgTaskFailureCode.EXECUTION_FAILED,
            failure_reason="abandon for tool path",
        )
    ).ok
    tool_created = await tool.invoke(
        {
            "task_id": "repair-tool",
            "parent_task_id": "parent-repair-val",
            "title": "Repair via tool",
            "description": "Tool exposes repairs_task_id",
            "required_capabilities": ["analysis"],
            "repairs_task_id": "child-orig",
        }
    )
    assert tool_created.success
    stored = await manager.get_task("repair-tool")
    assert stored is not None
    assert stored.metadata["repairs_task_id"] == "child-orig"


@pytest.mark.asyncio
async def test_create_repair_enforces_retry_limit_and_updates_retry_count(org_manager):
    manager, _ = org_manager
    creator = OrgTaskCreator(
        creator_type="team_leader",
        creator_id="leader-a",
        organization_id="org-1",
        team_id="team-a",
    )
    await manager.create_task(
        task_id="parent-retry",
        title="Parent",
        description="Parent",
        required_capabilities=["coordination"],
        created_by=OrgTaskCreator(
            creator_type="client",
            creator_id="client-1",
            organization_id="org-1",
        ),
    )
    await manager.claim_task(task_id="parent-retry", team_id="team-a")
    await _select_hierarchical_aggregation(manager, root_task_id="parent-retry")
    await manager.create_task(
        task_id="child-retry",
        parent_task_id="parent-retry",
        title="Original",
        description="Has retry budget",
        required_capabilities=["analysis"],
        metadata={"retry_limit": 1},
        created_by=creator,
    )
    await manager.claim_task(task_id="child-retry", team_id="team-b")
    assert (
        await manager.fail_task(
            task_id="child-retry",
            team_id="team-b",
            failure_code=OrgTaskFailureCode.EXECUTION_FAILED,
            failure_reason="broken",
        )
    ).ok

    first = await manager.create_task(
        task_id="repair-1",
        parent_task_id="parent-retry",
        title="Repair 1",
        description="Allowed",
        required_capabilities=["analysis"],
        repairs_task_id="child-retry",
        created_by=creator,
    )
    assert first.ok
    original = await manager.get_task("child-retry")
    assert original is not None
    assert original.metadata["retry_limit"] == 1
    assert original.metadata["retry_count"] == 1

    await manager.claim_task(task_id="repair-1", team_id="team-b")
    assert (
        await manager.fail_task(
            task_id="repair-1",
            team_id="team-b",
            failure_code=OrgTaskFailureCode.EXECUTION_FAILED,
            failure_reason="abandoned attempt",
        )
    ).ok

    second = await manager.create_task(
        task_id="repair-2",
        parent_task_id="parent-retry",
        title="Repair 2",
        description="Over limit",
        required_capabilities=["analysis"],
        repairs_task_id="child-retry",
        created_by=creator,
    )
    assert not second.ok
    assert "retry_limit reached" in second.reason
    original = await manager.get_task("child-retry")
    assert original is not None
    assert original.metadata["retry_count"] == 1


@pytest.mark.asyncio
async def test_review_task_locks_accepted_and_rejected_after_repair(org_manager):
    manager, _ = org_manager
    _, leader_creator = _org1_creators()
    await _seed_org1_parent_child(manager, parent_id="parent-lock-review", child_id="child-lock-review")
    assert (
        await manager.complete_task(
            task_id="child-lock-review",
            team_id="team-b",
            output_abstract="Initial result",
        )
    ).ok
    assert (
        await manager.review_task(
            task_id="child-lock-review",
            reviewer_team_id="team-a",
            review_status=OrgTaskReviewStatus.REJECTED,
            verdict="Needs fix",
        )
    ).ok

    # Before a repair exists, reviewer may still change the verdict.
    flip = await manager.review_task(
        task_id="child-lock-review",
        reviewer_team_id="team-a",
        review_status=OrgTaskReviewStatus.NEEDS_REVISION,
        verdict="Clarify acceptance criteria",
    )
    assert flip.ok

    assert (
        await manager.create_task(
            task_id="child-lock-repair",
            parent_task_id="parent-lock-review",
            title="Repair",
            description="Fix",
            required_capabilities=["analysis"],
            repairs_task_id="child-lock-review",
            created_by=leader_creator,
        )
    ).ok

    locked = await manager.review_task(
        task_id="child-lock-review",
        reviewer_team_id="team-a",
        review_status=OrgTaskReviewStatus.ACCEPTED,
        verdict="Too late",
    )
    assert not locked.ok
    assert "locked after repair" in locked.reason


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["rejected", "failed"])
async def test_superseded_child_unblocks_parent_after_accepted_repair(org_manager, terminal):
    manager, _ = org_manager
    parent_creator, leader_creator = _org1_creators()
    parent_id = f"parent-{terminal}"
    child_id = f"child-{terminal}"
    repair_id = f"child-{terminal}-fix"
    await _seed_org1_parent_child(manager, parent_id=parent_id, child_id=child_id)

    if terminal == "rejected":
        assert (await manager.complete_task(task_id=child_id, team_id="team-b", output_abstract="Initial result")).ok
        assert (
            await manager.review_task(
                task_id=child_id,
                reviewer_team_id="team-a",
                review_status=OrgTaskReviewStatus.REJECTED,
                verdict="Needs fix",
            )
        ).ok
    else:
        assert (
            await manager.fail_task(
                task_id=child_id,
                team_id="team-b",
                failure_code=OrgTaskFailureCode.EXECUTION_FAILED,
                failure_reason="blocked",
            )
        ).ok

    assert not await manager.can_complete_parent_task(parent_task_id=parent_id, team_id="team-a")
    blocked = await manager.complete_task(task_id=parent_id, team_id="team-a")
    assert not blocked.ok
    assert "not superseded" in blocked.reason

    repair = await manager.create_task(
        task_id=repair_id,
        parent_task_id=parent_id,
        title="Repair",
        description="Fix terminal child",
        required_capabilities=["analysis"],
        repairs_task_id=child_id,
        created_by=leader_creator,
    )
    assert repair.ok
    await manager.claim_task(task_id=repair_id, team_id="team-b")

    concurrent = await manager.create_task(
        task_id=f"{repair_id}-concurrent",
        parent_task_id=parent_id,
        title="Concurrent repair",
        description="Should be rejected while first repair is active",
        required_capabilities=["analysis"],
        repairs_task_id=child_id,
        created_by=leader_creator,
    )
    assert not concurrent.ok
    assert "already has an active repair" in concurrent.reason

    assert (
        await manager.complete_task(
            task_id=repair_id,
            team_id="team-b",
            output_abstract="Repaired result",
        )
    ).ok
    assert not await manager.can_complete_parent_task(parent_task_id=parent_id, team_id="team-a")
    assert (
        await manager.review_task(
            task_id=repair_id,
            reviewer_team_id="team-a",
            review_status=OrgTaskReviewStatus.ACCEPTED,
            verdict="Fixed",
        )
    ).ok
    assert await manager.can_complete_parent_task(parent_task_id=parent_id, team_id="team-a")

    again = await manager.create_task(
        task_id=f"{repair_id}-2",
        parent_task_id=parent_id,
        title="Another repair",
        description="Should be rejected: original already superseded",
        required_capabilities=["analysis"],
        repairs_task_id=child_id,
        created_by=leader_creator,
    )
    assert not again.ok
    assert "already superseded by accepted repair" in again.reason
    assert (await manager.complete_task(task_id=parent_id, team_id="team-a")).ok


@pytest.mark.asyncio
async def test_repair_without_repairs_task_id_does_not_unblock_rejected_child(org_manager):
    manager, _ = org_manager
    _, leader_creator = _org1_creators()
    await _seed_org1_parent_child(manager, parent_id="parent-no-link", child_id="child-no-link")
    assert (await manager.complete_task(task_id="child-no-link", team_id="team-b", output_abstract="Initial result")).ok
    assert (
        await manager.review_task(
            task_id="child-no-link",
            reviewer_team_id="team-a",
            review_status=OrgTaskReviewStatus.REJECTED,
        )
    ).ok

    await manager.create_task(
        task_id="orphan-fix",
        parent_task_id="parent-no-link",
        title="Unlinked repair",
        description="Looks like a repair but no repairs_task_id",
        required_capabilities=["analysis"],
        created_by=leader_creator,
    )
    await manager.claim_task(task_id="orphan-fix", team_id="team-b")
    assert (
        await manager.complete_task(
            task_id="orphan-fix",
            team_id="team-b",
            output_abstract="Unlinked repair result",
        )
    ).ok
    assert (
        await manager.review_task(
            task_id="orphan-fix",
            reviewer_team_id="team-a",
            review_status=OrgTaskReviewStatus.ACCEPTED,
        )
    ).ok

    assert not await manager.can_complete_parent_task(parent_task_id="parent-no-link", team_id="team-a")
    blocked = await manager.complete_task(task_id="parent-no-link", team_id="team-a")
    assert not blocked.ok
    assert "child-no-link" in blocked.reason


@pytest.mark.asyncio
async def test_abandoned_repair_allows_next_repair_of_original(org_manager):
    """Rejected intermediate repair does not block a second repair that targets the original."""
    manager, _ = org_manager
    _, leader_creator = _org1_creators()
    await _seed_org1_parent_child(manager, parent_id="parent-one-level", child_id="child-a")
    assert (await manager.complete_task(task_id="child-a", team_id="team-b", output_abstract="Original result")).ok
    assert (
        await manager.review_task(
            task_id="child-a",
            reviewer_team_id="team-a",
            review_status=OrgTaskReviewStatus.REJECTED,
        )
    ).ok

    first_repair = await manager.create_task(
        task_id="child-b",
        parent_task_id="parent-one-level",
        title="child-b",
        description="child-b",
        required_capabilities=["analysis"],
        repairs_task_id="child-a",
        created_by=leader_creator,
    )
    assert first_repair.ok
    await manager.claim_task(task_id="child-b", team_id="team-b")
    assert (await manager.complete_task(task_id="child-b", team_id="team-b", output_abstract="First repair result")).ok
    assert (
        await manager.review_task(
            task_id="child-b",
            reviewer_team_id="team-a",
            review_status=OrgTaskReviewStatus.REJECTED,
        )
    ).ok

    fix_a = await manager.create_task(
        task_id="child-d",
        parent_task_id="parent-one-level",
        title="Repair of A",
        description="Points at original",
        required_capabilities=["analysis"],
        repairs_task_id="child-a",
        created_by=leader_creator,
    )
    assert fix_a.ok
    await manager.claim_task(task_id="child-d", team_id="team-b")
    assert (
        await manager.complete_task(
            task_id="child-d",
            team_id="team-b",
            output_abstract="Accepted repair result",
        )
    ).ok
    assert (
        await manager.review_task(
            task_id="child-d",
            reviewer_team_id="team-a",
            review_status=OrgTaskReviewStatus.ACCEPTED,
        )
    ).ok
    assert await manager.can_complete_parent_task(parent_task_id="parent-one-level", team_id="team-a")
    assert (await manager.complete_task(task_id="parent-one-level", team_id="team-a")).ok


@pytest.mark.asyncio
async def test_active_teams_can_create_and_join_organization(active_organization_runtime):
    runtime, agents, session_id = active_organization_runtime

    await runtime.ensure_control_tools(agents["team-a"], session_id=session_id)
    owner_tools = {tool.card.name: tool for tool in agents["team-a"].harness.tools}
    created = await owner_tools["org_create_organization"].invoke(
        {"organization_id": "org-active", "display_name": "Active Organization"}
    )
    assert created.success
    assert "next model call" in created.data["next_action"]
    assert created.data["owner_team_id"] == "team-a"
    assert agents["team-a"].team_backend.org_task_manager.organization_id == "org-active"
    owner_prompt = agents["team-a"].harness.system_prompt_builder.sections["organization_owner_lifecycle"]
    assert "org_dissolve_organization" in owner_prompt.content["en"]
    collaboration_prompt = agents["team-a"].harness.system_prompt_builder.sections["organization_collaboration"]
    assert "do not create a duplicate replacement" in collaboration_prompt.content["en"]
    assert "In-team ≠ cross-team" in collaboration_prompt.content["en"]
    assert "团内 ≠ 跨 Team" in collaboration_prompt.content["cn"]
    assert "Never pass a member name" in collaboration_prompt.content["en"]
    assert "before executing it or dispatching internal work" in collaboration_prompt.content["en"]
    assert "Handle ready own-Team results before waiting" in collaboration_prompt.content["en"]
    assert "开始执行或向内部成员派发工作前" in collaboration_prompt.content["cn"]
    assert "内部任务完成不等于组织任务完成" in collaboration_prompt.content["cn"]
    assert "never org_delegate_task the root" in collaboration_prompt.content["en"]
    assert "禁止对根任务调用 org_delegate_task" in collaboration_prompt.content["cn"]
    owner_tools = {tool.card.name: tool for tool in agents["team-a"].harness.tools}
    owner_tool_names = set(owner_tools)
    assert {"org_create_organization", "org_invite_team", "org_view_tasks"} <= owner_tool_names

    joined_result = await owner_tools["org_invite_team"].invoke({"organization_id": "org-active", "team_id": "team-b"})
    assert joined_result.success
    assert {leader["team_id"] for leader in joined_result.data["leaders"]} == {"team-a", "team-b"}
    assert agents["team-b"].team_backend.org_task_manager is agents["team-a"].team_backend.org_task_manager
    member_tool_names = {tool.card.name for tool in agents["team-b"].harness.tools}
    assert {"org_view_tasks", "org_review_task", "org_view_child_tasks"} <= member_tool_names
    assert (
        not {
            "org_create_summary_task",
            "org_attach_summary_sources",
            "org_view_summary_sources",
        }
        & member_tool_names
    )
    assert agents["team-b"].team_backend.messager.subscriptions

    with pytest.raises(ValueError, match="only the organization owner"):
        await runtime.invite_team(
            organization_id="org-active",
            inviter_team_id="team-b",
            target_team_id="team-c",
            session_id=session_id,
        )


@pytest.mark.asyncio
async def test_control_tools_follow_the_organization_flag(active_organization_runtime):
    """Control tools mount on the leader only while the flag stays open."""
    runtime, agents, session_id = active_organization_runtime
    leader = agents["team-a"]

    await runtime.ensure_control_tools(leader, session_id=session_id)
    assert any(tool.card.name.startswith("org_") for tool in leader.harness.tools)

    leader.spec.enable_organization = False
    leader.harness = FakeHarness()
    await runtime.ensure_control_tools(leader, session_id=session_id)
    assert not [tool.card.name for tool in leader.harness.tools]


@pytest.mark.asyncio
async def test_team_binding_skips_rehydration_when_organization_disabled(active_organization_runtime):
    """A closed flag leaves an existing organization binding unrestored."""
    runtime, agents, session_id = active_organization_runtime
    leader = agents["team-a"]
    await runtime.create_organization(
        organization_id="org-gated",
        owner_team_id="team-a",
        session_id=session_id,
    )
    assert leader.team_backend.org_task_manager is not None

    leader.spec.enable_organization = False
    leader.harness = FakeHarness()
    leader.team_backend.org_task_manager = None
    bound = await runtime.ensure_team_binding(
        team_id="team-a",
        session_id=session_id,
        agent=leader,
    )

    assert bound is False
    assert leader.team_backend.org_task_manager is None
    assert not [tool.card.name for tool in leader.harness.tools]


@pytest.mark.asyncio
async def test_joined_leader_is_woken_to_consider_open_org_task(active_organization_runtime):
    runtime, agents, session_id = active_organization_runtime
    await runtime.create_organization(
        organization_id="org-autoclaim",
        owner_team_id="team-a",
        session_id=session_id,
    )
    await runtime.invite_team(
        organization_id="org-autoclaim",
        inviter_team_id="team-a",
        target_team_id="team-b",
        session_id=session_id,
    )
    manager = agents["team-a"].team_backend.org_task_manager
    await manager.create_task(
        task_id="task-autoclaim",
        title="Analysis task",
        description="A task matching team-b's capabilities.",
        required_capabilities=["analysis"],
        created_by=OrgTaskCreator(
            creator_type="client",
            creator_id="client",
            organization_id="org-autoclaim",
        ),
    )

    turns = []

    async def run_organization_turn(**kwargs):
        turns.append(kwargs)
        return True

    runtime._team_runtime_manager.run_organization_turn = run_organization_turn
    topic_id = OrgTopic.TASK.build(session_id, "org-autoclaim")
    handler = next(
        handler for topic, handler in agents["team-b"].team_backend.messager.subscriptions if topic == topic_id
    )
    await handler(
        OrgEventMessage.from_event(
            OrgTaskCreatedEvent(
                organization_id="org-autoclaim",
                team_id="team-a",
                task_id="task-autoclaim",
                root_task_id="task-autoclaim",
            )
        )
    )
    await asyncio.sleep(0)
    worker = runtime._leader_turn_workers.get((session_id, "team-b"))
    if worker is not None:
        await worker

    assert turns[0]["team_name"] == "team-b"
    assert turns[0]["session_id"] == session_id
    assert "task-autoclaim" in turns[0]["inputs"]["query"]


@pytest.mark.asyncio
async def test_claimed_task_wakes_claiming_team_to_execute(active_organization_runtime):
    runtime, agents, session_id = active_organization_runtime
    agents["team-b"].spec.metadata["capabilities"] = ["testing"]
    await runtime.create_organization(
        organization_id="org-claimed-task",
        owner_team_id="team-a",
        session_id=session_id,
    )
    await runtime.invite_team(
        organization_id="org-claimed-task",
        inviter_team_id="team-a",
        target_team_id="team-b",
        session_id=session_id,
    )
    manager = agents["team-a"].team_backend.org_task_manager
    await manager.create_task(
        task_id="claimed-test-task",
        title="Run tests",
        description="Execute the assigned test work.",
        required_capabilities=["testing"],
        created_by=OrgTaskCreator(
            creator_type="client",
            creator_id="client",
            organization_id="org-claimed-task",
        ),
    )
    assert (
        await manager.claim_task(
            task_id="claimed-test-task",
            team_id="team-b",
        )
    ).ok

    turns = []

    async def run_organization_turn(**kwargs):
        turns.append(kwargs)
        return True

    runtime._team_runtime_manager.run_organization_turn = run_organization_turn
    topic_id = OrgTopic.TASK.build(session_id, "org-claimed-task")
    handler = next(
        handler for topic, handler in agents["team-b"].team_backend.messager.subscriptions if topic == topic_id
    )
    await handler(
        OrgEventMessage.from_event(
            OrgTaskClaimedEvent(
                organization_id="org-claimed-task",
                team_id="team-b",
                task_id="claimed-test-task",
                claimed_by_team_id="team-b",
            )
        )
    )
    for _ in range(20):
        if turns:
            break
        await asyncio.sleep(0.01)

    assert turns[0]["team_name"] == "team-b"
    prompt = turns[0]["inputs"]["query"]
    assert "claimed-test-task" in prompt
    assert "org_update_task(action='start')" in prompt
    assert "org_update_task(action='complete')" in prompt
    assert "org_create_task(parent_task_id='claimed-test-task')" in prompt
    assert "org_view_child_tasks" in prompt


@pytest.mark.asyncio
async def test_task_execution_prompts_describe_child_decomposition(active_organization_runtime):
    runtime, _, session_id = active_organization_runtime
    scheduled: list[dict] = []

    def capture_prompt(**kwargs):
        scheduled.append(kwargs)

    runtime._schedule_leader_turn = capture_prompt
    runtime._schedule_delegated_turn(
        team_id="team-a",
        session_id=session_id,
        task_id="delegated-parent",
        organization_id="org-1",
    )
    runtime._schedule_parent_review_turn(
        team_id="team-a",
        session_id=session_id,
        child_task_id="child-1",
        parent_task_id="parent-1",
        organization_id="org-1",
    )

    assert "org_create_task(parent_task_id='delegated-parent')" in scheduled[0]["prompt"]
    assert "org_view_child_tasks" in scheduled[0]["prompt"]
    assert "repairs_task_id=child-1" in scheduled[1]["prompt"]
    assert "org_create_task" in scheduled[1]["prompt"]
    assert scheduled[1]["relay_source"] == "org_root_background"


@pytest.mark.asyncio
async def test_summary_execution_prompt_requires_source_aggregation_only(active_organization_runtime):
    """Summary execution must not inherit the normal delegated-task decomposition prompt."""
    runtime, _, session_id = active_organization_runtime
    prompts: list[str] = []

    def capture_prompt(**kwargs):
        prompts.append(kwargs["prompt"])

    runtime._schedule_leader_turn = capture_prompt
    runtime.schedule_summary_execution(
        team_id="summary-team",
        session_id=session_id,
        task_id="summary-task-1",
        organization_id="org-1",
        execution_id="execution-1",
        root_task_id="root-1",
    )

    assert len(prompts) == 1
    assert "org_summary_get_inputs(summary_task_id='summary-task-1')" in prompts[0]
    assert "execution_id=execution-1" in prompts[0]
    assert "Do NOT create child tasks" in prompts[0]
    assert "org_summary_complete" in prompts[0]
    assert "not Summary Task completion" in prompts[0]
    assert "does not change this Team's two-tool protocol" in prompts[0]
    assert "org_create_task(parent_task_id=" not in prompts[0]
    assert "root_task and summary_task" in prompts[0]
    assert "Do not replace a requested artifact with a report" in prompts[0]
    assert "Do not send that short text to source-integrator or delivery-drafter" in prompts[0]
    assert "disagreements that would change the conclusion" in prompts[0]
    assert str(organization_workspace_dir("org-1", session_id) / "summary") in prompts[0]

    runtime.schedule_summary_execution(
        team_id="summary-team",
        session_id=session_id,
        task_id="summary-task-1",
        organization_id="org-1",
        execution_id="execution-1",
        root_task_id="root-1",
    )
    assert len(prompts) == 1


def test_claimed_root_prompt_distinguishes_aggregation_modes(active_organization_runtime):
    """Keep Root Leader guidance aligned with the two mutually exclusive aggregation paths."""
    runtime, _, session_id = active_organization_runtime
    scheduled: list[dict] = []
    runtime._schedule_leader_turn = lambda **kwargs: scheduled.append(kwargs)

    runtime._schedule_claimed_task_execution_turn(
        team_id="team-a",
        session_id=session_id,
        task_id="root-task",
        organization_id="org-1",
    )

    assert len(scheduled) == 1
    prompt = scheduled[0]["prompt"]
    assert "HIERARCHICAL" in prompt
    from openjiuwen.agent_teams.prompts.loader import load_template

    assert str(load_template("org_root_aggregation", "en").content).strip() in prompt
    assert "its final output itself satisfies the root" in prompt
    assert "Domain orthogonality does not change this condition" in prompt
    assert "do not invent a final integrator" in prompt
    assert "complete the root yourself" in prompt
    assert "SUMMARY_TEAM" in prompt
    assert "must choose SUMMARY_TEAM" in prompt
    assert "parallel independent domain conclusions" in prompt
    assert "org_create_summary_execution" in prompt
    assert "Do not directly complete a SUMMARY_TEAM root" in prompt
    assert scheduled[0]["relay_source"] == "org_root_background"


@pytest.mark.asyncio
async def test_distributed_parent_notification_waits_for_a_reviewed_child(org_manager):
    from openjiuwen.agent_teams.organization.runtime import _TeamNotificationState

    pool, _ = org_manager
    await pool.register_leader(team_id="team-a", leader_id="leader-a")
    await pool.register_leader(team_id="team-b", leader_id="leader-b")
    _, leader = _org1_creators()
    assert (await pool.create_task(task_id="root", title="Root", description="Root",
                                  required_capabilities=["analysis"], created_by=leader)).ok
    assert (await pool.claim_task(task_id="root", team_id="team-a")).ok
    await _select_hierarchical_aggregation(pool, root_task_id="root")
    runtime = OrganizationRuntimeManager(SimpleNamespace())
    runtime._distributed_org_teams["session-1", "org-1", "team-a"] = _TeamNotificationState(set())
    scheduled = []
    runtime._schedule_parent_ready_turn = lambda **kw: scheduled.append(kw["parent_task_id"])

    async def scan():
        await runtime._resume_parent_followups(manager=SimpleNamespace(organization_id="org-1", task_pool=pool),
                                               team_id="team-a", session_id="session-1")

    await scan()
    assert not scheduled
    await _create_claimed_child(pool, creator=leader, parent_id="root", child_id="child")
    await scan()
    assert not scheduled
    assert (await pool.complete_task(task_id="child", team_id="team-b", output_abstract="Done")).ok
    assert (await pool.review_task(task_id="child", reviewer_team_id="team-a",
                                   review_status=OrgTaskReviewStatus.ACCEPTED)).ok
    await scan()
    assert scheduled == ["root"]


@pytest.mark.asyncio
async def test_parent_followup_recovery_skips_summary_team_work():
    """Recovery keeps hierarchical follow-ups but never asks a Root Leader to finish a Summary Task."""
    summary_task = SimpleNamespace(
        task_id="summary-task",
        task_type="organization.summary",
        parent_task_id=None,
        status=OrgTaskStatus.IN_PROGRESS,
        unclaimed=None,
        failure_code=None,
    )
    summary_root = SimpleNamespace(
        task_id="summary-root",
        task_type="organization.task",
        parent_task_id=None,
        status=OrgTaskStatus.IN_PROGRESS,
        unclaimed=None,
        failure_code=None,
        aggregation=SimpleNamespace(
            mode=OrgTaskAggregationMode.SUMMARY_TEAM,
            summary_task_id="summary-task",
        ),
    )
    hierarchical_root = SimpleNamespace(
        task_id="hierarchical-root",
        task_type="organization.task",
        parent_task_id=None,
        status=OrgTaskStatus.IN_PROGRESS,
        unclaimed=None,
        failure_code=None,
        aggregation=SimpleNamespace(
            mode=OrgTaskAggregationMode.HIERARCHICAL,
            summary_task_id=None,
        ),
    )
    tasks = {task.task_id: task for task in (summary_task, summary_root, hierarchical_root)}

    class FakeTaskPool:
        async def list_pending_reviews(self, *, team_id):
            return []

        async def list_tasks_created_by_team(self, *, team_id):
            return list(tasks.values())

        async def get_task(self, task_id):
            return tasks[task_id]

        async def can_complete_parent_task(self, *, parent_task_id, team_id):
            return parent_task_id == "hierarchical-root"

    runtime = OrganizationRuntimeManager(SimpleNamespace())
    scheduled = []
    runtime._schedule_parent_ready_turn = lambda **kwargs: scheduled.append(kwargs["parent_task_id"])
    manager = SimpleNamespace(organization_id="org-1", task_pool=FakeTaskPool())

    await runtime._resume_parent_followups(manager=manager, team_id="team-a", session_id="session-1")

    assert scheduled == ["hierarchical-root"]


@pytest.mark.asyncio
async def test_summary_execution_tool_uses_fresh_task_status_for_initial_schedule():
    """A stale bind result must not prevent a newly delegated Summary Task from running."""

    class FakeTask:
        """Provide the minimal task surface consumed by the summary-execution tool."""

        def __init__(self, task_id: str, status: OrgTaskStatus) -> None:
            self.task_id = task_id
            self.status = status

        def brief(self) -> dict[str, str]:
            """Return a compact tool response like an organization task."""

            return {"task_id": self.task_id, "status": self.status.value}

    class FakeManager:
        """Expose a stale bind snapshot and a fresh delegated task-store read."""

        organization_id = "org-summary"

        def __init__(self) -> None:
            self.root = SimpleNamespace(
                assignment=SimpleNamespace(team_id="root-team"),
                aggregation=SimpleNamespace(mode=OrgTaskAggregationMode.SUMMARY_TEAM),
            )
            self.stale_summary = FakeTask("summary-task", OrgTaskStatus.WAITING_SOURCES)
            self.fresh_summary = FakeTask("summary-task", OrgTaskStatus.DELEGATED)

        async def register_leader(self, **kwargs) -> None:
            """Satisfy the common leader-tool registration hook."""

        async def get_task(self, task_id: str):
            """Return the root once, then the fresh persisted Summary Task."""

            return self.root if task_id == "root-task" else self.fresh_summary

        async def create_summary_execution(self, **kwargs):
            """Create a Summary Task whose initial in-memory snapshot is waiting."""

            return SimpleNamespace(ok=True, task=self.stale_summary, reason=None)

        async def bind_summary_execution(self, **kwargs):
            """Return the stale snapshot just as the real bind path can do."""

            return SimpleNamespace(ok=True, task=self.stale_summary, reason=None)

        async def get_summary_execution(self, **kwargs):
            """Expose the durable execution state after activation."""

            return SimpleNamespace(
                status=OrgSummaryExecutionStatus.RUNNING.value,
                execution_id="execution-1",
                root_task_id="root-task",
            )

    class FakeRuntime:
        """Capture the direct Summary Team wake-up without starting a harness."""

        def __init__(self) -> None:
            self.calls: list[dict[str, str]] = []

        async def ensure_summary_team(self, **kwargs):
            """Return the lazily provisioned shared team identity."""

            return "summary-team", "summary-leader"

        def schedule_summary_execution(self, **kwargs) -> None:
            """Record the direct scheduling request for assertion."""

            self.calls.append(kwargs)

    manager = FakeManager()
    runtime = FakeRuntime()
    tool = OrgCreateSummaryExecutionTool(
        manager=manager,
        team_id="root-team",
        leader_id="root-leader",
        runtime_manager=runtime,
        session_id="session-summary",
    )
    assert "Do not use this tool for HIERARCHICAL roots" in tool.card.description
    assert "SUMMARY_TEAM" in tool.card.input_params["properties"]["root_task_id"]["description"]

    result = await tool.invoke(
        {
            "root_task_id": "root-task",
            "title": "Summary",
            "description": "Summary",
            "source_task_ids": ["source-task"],
        }
    )

    assert result.success
    assert result.data["status"] == OrgTaskStatus.DELEGATED
    assert "End this turn instead of polling" in result.data["next_action"]
    assert runtime.calls == [
        {
            "team_id": "summary-team",
            "session_id": "session-summary",
            "task_id": "summary-task",
            "organization_id": "org-summary",
            "execution_id": "execution-1",
            "root_task_id": "root-task",
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("source_state", ["unfinished", "PENDING", "REJECTED", "NEEDS_REVISION", "ACCEPTED"])
async def test_summary_creation_reports_bound_source_blockers_and_resumes_after_review(org_manager, source_state):
    """Owner contributions need acceptance; waiting feedback must identify the actual bound blockers."""
    from unittest.mock import AsyncMock, Mock

    manager, _ = org_manager
    for team in ("team-a", "team-b"):
        await manager.register_leader(team_id=team, leader_id=f"leader-{team}")
    leader = OrgTaskCreator(
        creator_type="team_leader", creator_id="leader-a", organization_id="org-1", team_id="team-a",
    )
    root = await manager.create_task(
        task_id="feedback-root", title="Root", description="Root", required_capabilities=["analysis"],
        created_by=leader,
    )
    assert root.ok
    assert (await manager.claim_task(task_id="feedback-root", team_id="team-a")).ok
    await _select_summary_aggregation(manager, root_task_id="feedback-root", leader=leader)
    for task_id, team in (("owner-source", "team-a"), ("expert-source", "team-b")):
        child = await manager.create_task(
            task_id=task_id, parent_task_id="feedback-root", title=task_id, description="Source",
            required_capabilities=["analysis"], delegated_to_team_id=team, created_by=leader,
        )
        assert child.ok
        if task_id == "owner-source" and source_state == "unfinished":
            continue
        assert (await manager.complete_task(task_id=task_id, team_id=team, output_abstract="Result")).ok
        if task_id == "expert-source" or source_state != "PENDING":
            status = OrgTaskReviewStatus.ACCEPTED if task_id == "expert-source" else OrgTaskReviewStatus(source_state)
            assert (await manager.review_task(
                task_id=task_id, reviewer_team_id="team-a", review_status=status,
            )).ok

    runtime = SimpleNamespace(
        ensure_summary_team=AsyncMock(return_value=("summary-team", "summary-leader")),
        schedule_summary_execution=Mock(),
        publish_organization_progress=AsyncMock(),
    )
    tool = OrgCreateSummaryExecutionTool(manager, "team-a", "leader-a", runtime, "session-1")
    inputs = {
        "root_task_id": "feedback-root", "task_id": "feedback-summary", "title": "Summary",
        "description": "Summary", "source_task_ids": ["owner-source", "expert-source"],
    }
    result = await tool.invoke(inputs)
    assert result.success
    if source_state == "ACCEPTED":
        assert result.data["status"] == OrgTaskStatus.DELEGATED
        assert "End this turn instead of polling" in result.data["next_action"]
        assert runtime.publish_organization_progress.call_args.args[2]["phase"] == "summary_execution_delegated"
        runtime.schedule_summary_execution.assert_called_once()
        return

    expected = [{
        "task_id": "owner-source",
        "task_status": "DELEGATED" if source_state == "unfinished" else "COMPLETED",
        "review_status": None if source_state == "unfinished" else source_state,
        "reviewer_team_id": "team-a",
    }]
    assert result.data["status"] == OrgTaskStatus.WAITING_SOURCES
    assert result.data["blocked_sources"] == expected
    assert "org_review_task" in result.data["next_action"]
    assert "own Team" in result.data["next_action"]
    assert "End this turn" not in result.data["next_action"]
    assert runtime.publish_organization_progress.call_args.args[2]["phase"] == "summary_execution_waiting_sources"
    runtime.schedule_summary_execution.assert_not_called()

    # Repeated creation must inspect persisted bindings, not a changed request's sources.
    repeated = await tool.invoke({**inputs, "source_task_ids": ["unbound-source"]})
    assert repeated.success
    assert repeated.data["blocked_sources"] == expected
    execution = await manager.get_summary_execution(summary_task_id="feedback-summary")
    assert execution.status == OrgSummaryExecutionStatus.WAITING_SOURCES.value
    assert (await manager.get_task_review("expert-source")).review_status is OrgTaskReviewStatus.ACCEPTED
    if source_state == "unfinished":
        assert (await manager.complete_task(
            task_id="owner-source", team_id="team-a", output_abstract="Owner result",
        )).ok
    review_tool = OrgReviewTaskTool(manager, "team-a", "leader-a")
    assert "own Team" in review_tool.card.description
    assert (await review_tool.invoke({"task_id": "owner-source", "review_status": "ACCEPTED"})).success
    execution = await manager.get_summary_execution(summary_task_id="feedback-summary")
    assert execution.status == OrgSummaryExecutionStatus.RUNNING.value
    assert await manager.activate_ready_summary_tasks() == []
    ready = await tool.invoke(inputs)
    assert ready.success
    assert ready.data["status"] == OrgTaskStatus.DELEGATED
    assert "blocked_sources" not in ready.data
    assert "End this turn instead of polling" in ready.data["next_action"]
    runtime.schedule_summary_execution.assert_called_once()


@pytest.mark.asyncio
async def test_summary_complete_requires_report_description():
    """A Summary Task must not complete with fields discarded by output validation."""

    class FakeManager:
        async def register_leader(self, **kwargs):
            return None

        async def get_task(self, task_id):
            return SimpleNamespace(
                task_type="organization.summary",
                assignment=SimpleNamespace(team_id="summary-team"),
            )

        async def complete_task(self, **kwargs):
            raise AssertionError("invalid report must not complete the task")

    tool = OrgSummaryCompleteTool(FakeManager(), "summary-team", "summary-leader")
    result = await tool.invoke(
        {"summary_task_id": "summary-task", "output_context": {"key_risks": ["risk"]}, "output_abstract": "short"}
    )
    assert not result.success
    assert "output_context.description" in result.error


@pytest.mark.asyncio
async def test_summary_complete_notifies_root_without_bypassing_root_leader():
    """A completed Summary Task notifies the Root Leader for verified delivery."""
    notices = []
    scheduled = []
    summary = SimpleNamespace(
        task_type="organization.summary",
        status=OrgTaskStatus.IN_PROGRESS,
        root_task_id="root-task",
        assignment=SimpleNamespace(team_id="summary-team"),
        brief=lambda: {"task_id": "summary-task"},
    )
    root = SimpleNamespace(task_id="root-task", assignment=SimpleNamespace(team_id="root-team"))

    class FakeManager:
        organization_id = "org-1"

        async def register_leader(self, **kwargs):
            return None

        async def get_task(self, task_id):
            return summary if task_id == "summary-task" else root

        async def complete_task(self, **kwargs):
            assert kwargs["output_context"].description == "Final report"
            return SimpleNamespace(ok=True, task=summary)

        async def get_summary_execution(self, **kwargs):
            return SimpleNamespace(execution_id="execution-1")

    class FakeMessages:
        async def send_leader_message(self, **kwargs):
            notices.append(kwargs)
            return SimpleNamespace(ok=True, data={"message_id": "message-1"})

    class FakeRuntime:
        def schedule_summary_completion_delivery(self, **kwargs):
            scheduled.append(kwargs)

    tool = OrgSummaryCompleteTool(
        FakeManager(), "summary-team", "summary-leader", FakeMessages(), FakeRuntime(), "session-1"
    )
    result = await tool.invoke(
        {
            "summary_task_id": "summary-task",
            "output_context": {"description": "Final report"},
            "output_abstract": "Short report",
        }
    )
    assert result.success
    assert notices[0]["to_team_id"] == "root-team"
    assert notices[0]["metadata"] == {
        "kind": "summary_completed",
        "execution_id": "execution-1",
        "root_task_id": "root-task",
        "summary_task_id": "summary-task",
    }
    assert scheduled[0]["team_id"] == "root-team"
    assert scheduled[0]["message_id"] == "message-1"


def test_summary_completion_delivery_turn_requires_root_leader_verification():
    """The Root Leader must read and verify a summary before delivering it."""
    runtime = OrganizationRuntimeManager(SimpleNamespace())
    scheduled = []
    runtime._schedule_leader_turn = lambda **kwargs: scheduled.append(kwargs)

    runtime._schedule_summary_completion_delivery_turn(
        team_id="root-team",
        session_id="session-1",
        message_id="message-1",
        organization_id="org-1",
        metadata={
            "execution_id": "execution-1",
            "root_task_id": "root-task",
            "summary_task_id": "summary-task",
        },
    )

    assert len(scheduled) == 1
    prompt = scheduled[0]["prompt"]
    assert "org_get_leader_message" in prompt
    assert "root-task" in prompt
    assert "summary-task" in prompt
    assert "org_ack_leader_message" in prompt
    assert "org_summary_complete" in prompt
    assert "directly deliver the verified final report" in prompt
    assert scheduled[0]["relay_source"] == "org_root_delivery"


@pytest.mark.asyncio
async def test_summary_turn_skips_completed_execution_and_starts_active_task():
    """A queued Summary Team turn must be checked against durable state before running."""
    task = SimpleNamespace(task_id="summary-task", status=OrgTaskStatus.COMPLETED)
    execution = SimpleNamespace(status=OrgSummaryExecutionStatus.COMPLETED.value)
    started = []
    turns = []

    class FakeTaskManager:
        async def get_task(self, task_id):
            return task

        async def get_summary_execution(self, *, summary_task_id):
            return execution

        async def start_task(self, *, task_id, team_id):
            started.append(task_id)
            task.status = OrgTaskStatus.IN_PROGRESS
            return SimpleNamespace(ok=True)

    entry = SimpleNamespace(
        current_session_id="session-1",
        state=RuntimeState.PAUSED,
        agent=SimpleNamespace(team_backend=SimpleNamespace(org_task_manager=FakeTaskManager())),
    )

    class FakePool:
        async def get(self, team_id):
            return entry

    runtime = OrganizationRuntimeManager(SimpleNamespace(pool=FakePool()))

    async def run_turn(team_id, session_id, inputs):
        turns.append(inputs)
        execution.status = OrgSummaryExecutionStatus.COMPLETED.value
        return True

    runtime._run_leader_turn = run_turn
    runtime.schedule_summary_execution(
        team_id="summary-team",
        session_id="session-1",
        task_id="summary-task",
        organization_id="org-1",
        execution_id="execution-1",
        root_task_id="root-1",
    )
    await asyncio.sleep(0.01)
    assert not turns

    task.status = OrgTaskStatus.DELEGATED
    execution.status = OrgSummaryExecutionStatus.RUNNING.value
    runtime.schedule_summary_execution(
        team_id="summary-team",
        session_id="session-1",
        task_id="summary-task",
        organization_id="org-1",
        execution_id="execution-1",
        root_task_id="root-1",
    )
    await asyncio.sleep(0.01)
    assert started == ["summary-task"]
    assert len(turns) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True])
async def test_closeout_scope_covers_host_activation_and_restores_on_exit(cancelled):
    from unittest.mock import AsyncMock

    from openjiuwen.agent_teams.organization.runtime import _is_summary_closeout

    entry = SimpleNamespace(current_session_id="session", state=RuntimeState.PAUSED,
                            agent=SimpleNamespace(spec=SimpleNamespace(metadata={"summary_team": True})))
    runtime = OrganizationRuntimeManager(SimpleNamespace(pool=SimpleNamespace(get=AsyncMock(return_value=entry))))

    async def run_turn(team_id, session_id, inputs):
        assert _is_summary_closeout(team_id)
        assert not _is_summary_closeout("owner")
        if cancelled:
            raise asyncio.CancelledError
        return True

    runtime._summary_turn_runner = run_turn
    if cancelled:
        with pytest.raises(asyncio.CancelledError):
            await runtime._run_leader_turn("summary", "session", {"_org_summary_closeout": True})
    else:
        assert await runtime._run_leader_turn("summary", "session", {"_org_summary_closeout": True})
    assert not _is_summary_closeout("summary")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    ["completed", "recovered", "unfinished", "notice_failed", "shutdown", "removed", "cancelled", "running", "failed"],
)
async def test_summary_closeout_is_bounded_and_respects_stop(outcome):
    """Only a naturally paused, unfinished execution gets one closeout turn."""
    from unittest.mock import AsyncMock

    task = SimpleNamespace(task_id="summary", status=OrgTaskStatus.IN_PROGRESS)
    execution = SimpleNamespace(execution_id="execution", status="RUNNING", root_task_id="root")
    root = SimpleNamespace(
        created_by=OrgTaskCreator(
            creator_type="leader", creator_id="creator", organization_id="org", team_id="creator-team"
        ),
        assignment=SimpleNamespace(team_id="owner"),
    )
    task_manager = SimpleNamespace(
        organization_id="org",
        get_task=AsyncMock(side_effect=lambda task_id: root if task_id == "root" else task),
        get_summary_execution=AsyncMock(return_value=execution),
    )
    messages = SimpleNamespace(send_leader_message=AsyncMock(return_value=SimpleNamespace(ok=True)))
    if outcome == "notice_failed":
        messages.send_leader_message.side_effect = RuntimeError("transport unavailable")
    agent = SimpleNamespace(
        spec=SimpleNamespace(language="en"),
        is_shutdown_requested=AsyncMock(return_value=outcome == "shutdown"),
        team_backend=SimpleNamespace(org_task_manager=task_manager, org_message_service=messages),
    )
    entry = SimpleNamespace(current_session_id="session", state=RuntimeState.PAUSED, agent=agent)
    pool = SimpleNamespace(get=AsyncMock(return_value=entry))
    runtime = OrganizationRuntimeManager(SimpleNamespace(pool=pool))
    turns = []

    async def run_turn(team_id, session_id, inputs):
        turns.append(inputs)
        if outcome == "cancelled":
            raise asyncio.CancelledError
        if outcome == "completed" or (outcome == "recovered" and len(turns) == 2):
            execution.status = "COMPLETED"
            task.status = OrgTaskStatus.COMPLETED
        if outcome == "removed":
            pool.get.return_value = None
        if outcome == "running":
            entry.state = RuntimeState.RUNNING
        if outcome == "failed":
            execution.status = "FAILED"
        runtime.schedule_summary_execution(
            team_id="summary-team",
            session_id="session",
            task_id="summary",
            organization_id="org",
            execution_id="execution",
            root_task_id="root",
        )
        return True

    runtime._run_leader_turn = run_turn
    try:
        runtime.schedule_summary_execution(
            team_id="summary-team",
            session_id="session",
            task_id="summary",
            organization_id="org",
            execution_id="execution",
            root_task_id="root",
        )
        worker = runtime._leader_turn_workers[("session", "summary-team")]
        await asyncio.gather(worker, return_exceptions=True)
        assert len(turns) == (2 if outcome in {"unfinished", "recovered", "notice_failed"} else 1)
        assert messages.send_leader_message.await_count == (1 if outcome in {"unfinished", "notice_failed"} else 0)
        if outcome in {"unfinished", "notice_failed"}:
            assert messages.send_leader_message.call_args.kwargs["to_team_id"] == "owner"
            assert turns[1]["_org_summary_closeout"] is True
            assert "org_summary_complete" in turns[1]["query"]
            assert "Do not restart research" in turns[1]["query"]
            assert str(organization_workspace_dir("org", "session") / "summary") in turns[1]["query"]
            runtime.schedule_summary_execution(
                team_id="summary-team",
                session_id="session",
                task_id="summary",
                organization_id="org",
                execution_id="execution",
                root_task_id="root",
            )
            assert not runtime._leader_turn_queues
    finally:
        await runtime.close()

@pytest.mark.asyncio
async def test_recreated_leader_regains_org_tools_and_subscription(active_organization_runtime):
    runtime, agents, session_id = active_organization_runtime
    await runtime.create_organization(
        organization_id="org-rebind",
        owner_team_id="team-a",
        session_id=session_id,
    )
    await runtime.invite_team(
        organization_id="org-rebind",
        inviter_team_id="team-a",
        target_team_id="team-b",
        session_id=session_id,
    )

    original = agents["team-b"].team_backend
    recreated_backend = FakeBackend(
        team_name="team-b",
        leader_id="leader-team-b",
        db=original.db,
        messager=FakeMessager(),
    )
    recreated_agent = FakeAgent(recreated_backend)
    await runtime._team_runtime_manager.pool.add(
        ActiveTeam(
            team_name="team-b",
            agent=recreated_agent,
            current_session_id=session_id,
            state=RuntimeState.PAUSED,
        )
    )

    assert await runtime.ensure_team_binding(
        team_id="team-b",
        session_id=session_id,
        agent=recreated_agent,
    )
    tool_names = {tool.card.name for tool in recreated_agent.harness.tools}
    assert {"org_view_tasks", "org_claim_task", "org_update_task"} <= tool_names
    assert recreated_backend.messager.subscriptions


@pytest.mark.asyncio
async def test_cold_recovered_leader_rebinds_from_persisted_membership(active_organization_runtime):
    runtime, agents, session_id = active_organization_runtime
    await runtime.create_organization(
        organization_id="org-db-rebind",
        owner_team_id="team-a",
        session_id=session_id,
    )
    await runtime.invite_team(
        organization_id="org-db-rebind",
        inviter_team_id="team-a",
        target_team_id="team-b",
        session_id=session_id,
    )
    manager = agents["team-a"].team_backend.org_task_manager
    await manager.create_task(
        task_id="claimed-before-recovery",
        title="Resume test task",
        description="This task must resume after the Team is rebound.",
        required_capabilities=["analysis"],
        created_by=OrgTaskCreator(
            creator_type="client",
            creator_id="client",
            organization_id="org-db-rebind",
        ),
    )
    assert (
        await manager.claim_task(
            task_id="claimed-before-recovery",
            team_id="team-b",
        )
    ).ok

    # Model a process restart: the durable tables remain but the in-memory
    # runtime's membership map is empty and the leader is newly reconstructed.
    runtime._team_organizations.clear()
    original = agents["team-b"].team_backend
    recovered_backend = FakeBackend(
        team_name="team-b",
        leader_id="leader-team-b",
        db=original.db,
        messager=FakeMessager(),
    )
    recovered_agent = FakeAgent(recovered_backend)
    await runtime._team_runtime_manager.pool.add(
        ActiveTeam(
            team_name="team-b",
            agent=recovered_agent,
            current_session_id=session_id,
            state=RuntimeState.PAUSED,
        )
    )

    turns = []

    async def run_organization_turn(**kwargs):
        turns.append(kwargs)
        return True

    runtime._team_runtime_manager.run_organization_turn = run_organization_turn

    assert await runtime.ensure_team_binding(
        team_id="team-b",
        session_id=session_id,
        agent=recovered_agent,
    )
    assert recovered_backend.org_task_manager.organization_id == "org-db-rebind"
    assert {tool.card.name for tool in recovered_agent.harness.tools} >= {
        "org_create_task",
        "org_view_tasks",
        "org_review_task",
    }
    await asyncio.sleep(0)
    assert turns[0]["team_name"] == "team-b"
    assert "claimed-before-recovery" in turns[0]["inputs"]["query"]


@pytest.mark.asyncio
async def test_recovered_leader_discovers_matching_open_task(active_organization_runtime):
    runtime, agents, session_id = active_organization_runtime
    agents["team-b"].spec.metadata["capabilities"] = ["testing", "unit-test"]
    await runtime.create_organization(
        organization_id="org-open-recovery",
        owner_team_id="team-a",
        session_id=session_id,
    )
    await runtime.invite_team(
        organization_id="org-open-recovery",
        inviter_team_id="team-a",
        target_team_id="team-b",
        session_id=session_id,
    )
    manager = agents["team-a"].team_backend.org_task_manager
    await manager.create_task(
        task_id="open-before-recovery",
        title="Run tests",
        description="This task must be claimed after the Team is rebound.",
        required_capabilities=["testing", "unit-test"],
        created_by=OrgTaskCreator(
            creator_type="client",
            creator_id="client",
            organization_id="org-open-recovery",
        ),
    )

    runtime._team_organizations.clear()
    original = agents["team-b"].team_backend
    recovered_backend = FakeBackend(
        team_name="team-b",
        leader_id="leader-team-b",
        db=original.db,
        messager=FakeMessager(),
    )
    recovered_agent = FakeAgent(recovered_backend)
    recovered_agent.spec.metadata["capabilities"] = ["testing", "unit-test"]
    await runtime._team_runtime_manager.pool.add(
        ActiveTeam(
            team_name="team-b",
            agent=recovered_agent,
            current_session_id=session_id,
            state=RuntimeState.PAUSED,
        )
    )

    turns = []

    async def run_organization_turn(**kwargs):
        turns.append(kwargs)
        return True

    runtime._team_runtime_manager.run_organization_turn = run_organization_turn
    assert await runtime.ensure_team_binding(
        team_id="team-b",
        session_id=session_id,
        agent=recovered_agent,
    )
    await asyncio.sleep(0)

    assert turns[0]["team_name"] == "team-b"
    assert "open-before-recovery" in turns[0]["inputs"]["query"]
    assert "MUST call org_claim_task" in turns[0]["inputs"]["query"]


@pytest.mark.asyncio
async def test_rebind_resumes_durable_parent_followups(active_organization_runtime):
    """PENDING review, unrepaired FAILED/REJECTED, and completeable parent all rebuild on rebind."""
    runtime, agents, session_id = active_organization_runtime
    org_id = "org-resume-followups"
    manager, leader = await _seed_two_team_org(runtime, agents, session_id, org_id)

    await _create_claimed_parent(manager, org_id=org_id, parent_id="parent-open")
    await _create_claimed_child(manager, creator=leader, parent_id="parent-open", child_id="child-pending")
    await _create_claimed_child(manager, creator=leader, parent_id="parent-open", child_id="child-fail")
    await _create_claimed_child(manager, creator=leader, parent_id="parent-open", child_id="child-rej")
    assert (await manager.complete_task(task_id="child-pending", team_id="team-b", output_abstract="Result")).ok
    assert (
        await manager.fail_task(
            task_id="child-fail",
            team_id="team-b",
            failure_code=OrgTaskFailureCode.EXECUTION_FAILED,
            failure_reason="boom",
        )
    ).ok
    assert (await manager.complete_task(task_id="child-rej", team_id="team-b", output_abstract="Needs revision")).ok
    assert (
        await manager.review_task(
            task_id="child-rej",
            reviewer_team_id="team-a",
            review_status=OrgTaskReviewStatus.REJECTED,
            verdict="fix",
        )
    ).ok

    assert (
        await manager.create_task(
            task_id="parent-ready",
            parent_task_id="parent-open",
            title="Ready branch",
            description="A nested parent with accepted children.",
            required_capabilities=["coordination"],
            created_by=leader,
        )
    ).ok
    assert (await manager.claim_task(task_id="parent-ready", team_id="team-a")).ok
    assert (await manager.start_task(task_id="parent-ready", team_id="team-a")).ok
    await _create_claimed_child(manager, creator=leader, parent_id="parent-ready", child_id="child-ok")
    assert (
        await manager.complete_task(
            task_id="child-ok",
            team_id="team-b",
            output_abstract="Accepted result",
        )
    ).ok
    assert (
        await manager.review_task(
            task_id="child-ok",
            reviewer_team_id="team-a",
            review_status=OrgTaskReviewStatus.ACCEPTED,
        )
    ).ok

    prompts = [t["inputs"]["query"] for t in await _rebind_owner_after_clear(runtime, agents, session_id)]
    assert any("org_review_task" in p and "child-pending" in p for p in prompts)
    assert any("child-fail" in p and "failed" in p.lower() and "repairs_task_id=child-fail" in p for p in prompts)
    assert any("child-rej" in p and "REJECTED" in p and "repairs_task_id=child-rej" in p for p in prompts)
    assert any("parent-ready" in p and "accepted or superseded" in p and "org_update_task" in p for p in prompts)


@pytest.mark.asyncio
async def test_review_requested_wakes_reviewer_team(active_organization_runtime):
    runtime, agents, session_id = active_organization_runtime
    org_id = "org-completed-child"
    manager, leader = await _seed_two_team_org(runtime, agents, session_id, org_id)
    await _create_claimed_parent(manager, org_id=org_id, parent_id="parent")
    await _create_claimed_child(manager, creator=leader, parent_id="parent", child_id="child", claim=False)

    turns = _capture_org_turns(runtime)
    await _emit_team_task_event(
        agents,
        session_id,
        org_id,
        OrgTaskReviewRequestedEvent(
            organization_id=org_id,
            team_id="team-a",
            task_id="child",
            parent_task_id="parent",
            reviewer_team_id="team-a",
        ),
    )

    assert turns[0]["team_name"] == "team-a"
    prompt = turns[0]["inputs"]["query"]
    assert "child" in prompt
    assert "org_review_task" in prompt
    assert "repairs_task_id=child" in prompt
    assert "accepted or superseded by an accepted repair" in prompt
    assert "org_delegate_task the rejected child" in prompt
    assert "at most one" not in prompt
    assert "retry_limit" not in prompt
    assert "delegated_to_team_id" not in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["rejected", "failed"])
async def test_terminal_child_wakes_parent_for_repair(active_organization_runtime, mode):
    runtime, agents, session_id = active_organization_runtime
    org_id = f"org-{mode}-repair-wake"
    manager, leader = await _seed_two_team_org(runtime, agents, session_id, org_id)
    await _create_claimed_parent(manager, org_id=org_id, parent_id="parent")
    await _create_claimed_child(manager, creator=leader, parent_id="parent", child_id="child")

    if mode == "rejected":
        assert (await manager.complete_task(task_id="child", team_id="team-b", output_abstract="Needs revision")).ok
        event = OrgTaskReviewedEvent(
            organization_id=org_id,
            team_id="team-a",
            task_id="child",
            review_id="review-1",
            review_status=OrgTaskReviewStatus.REJECTED.value,
        )
    else:
        assert (
            await manager.fail_task(
                task_id="child",
                team_id="team-b",
                failure_code=OrgTaskFailureCode.EXECUTION_FAILED,
                failure_reason="dependency missing",
            )
        ).ok
        event = OrgTaskFailedEvent(
            organization_id=org_id,
            team_id="team-b",
            task_id="child",
            failure_code=OrgTaskFailureCode.EXECUTION_FAILED.value,
            failure_reason="dependency missing",
        )

    turns = _capture_org_turns(runtime)
    await _emit_team_task_event(agents, session_id, org_id, event)

    assert turns[0]["team_name"] == "team-a"
    prompt = turns[0]["inputs"]["query"]
    assert "org_create_task" in prompt
    assert "repairs_task_id=child" in prompt
    assert "delegated_to_team_id" in prompt
    assert "switching teams is optional" in prompt
    assert "retry_limit is reached" in prompt
    assert "org_update_task(action='failed')" in prompt
    assert "repair budget is exhausted" in prompt
    if mode == "rejected":
        assert "REJECTED" in prompt
        assert "do not call org_delegate_task on the rejected" in prompt.lower()
    else:
        assert "failed" in prompt.lower()
        assert "org_review_task" in prompt
        assert "EXECUTION_FAILED" in prompt
        assert "do not call org_delegate_task on the failed" in prompt.lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("siblings_pending", [False, True])
async def test_accepted_review_parent_ready_wake(active_organization_runtime, siblings_pending):
    runtime, agents, session_id = active_organization_runtime
    org_id = "org-accepted-ready" if not siblings_pending else "org-accepted-not-ready"
    manager, leader = await _seed_two_team_org(runtime, agents, session_id, org_id)
    await _create_claimed_parent(manager, org_id=org_id, parent_id="parent")
    await _create_claimed_child(manager, creator=leader, parent_id="parent", child_id="child-a")
    if siblings_pending:
        await _create_claimed_child(manager, creator=leader, parent_id="parent", child_id="child-b", claim=False)

    assert (
        await manager.complete_task(
            task_id="child-a",
            team_id="team-b",
            output_abstract="Accepted result",
        )
    ).ok
    assert (
        await manager.review_task(
            task_id="child-a",
            reviewer_team_id="team-a",
            review_status=OrgTaskReviewStatus.ACCEPTED,
        )
    ).ok
    assert await manager.can_complete_parent_task(parent_task_id="parent", team_id="team-a") is (not siblings_pending)

    turns = _capture_org_turns(runtime)
    await _emit_team_task_event(
        agents,
        session_id,
        org_id,
        OrgTaskReviewedEvent(
            organization_id=org_id,
            team_id="team-a",
            task_id="child-a",
            review_id="review-accepted",
            review_status=OrgTaskReviewStatus.ACCEPTED.value,
        ),
    )

    if siblings_pending:
        assert turns == []
    else:
        assert turns[0]["team_name"] == "team-a"
        prompt = turns[0]["inputs"]["query"]
        assert "parent" in prompt
        assert "org_update_task(action='complete')" in prompt


@pytest.mark.asyncio
async def test_accepted_last_child_wakes_summary_team_root(active_organization_runtime):
    """The Root Leader receives the final-step wake for SUMMARY_TEAM as well."""
    runtime, agents, session_id = active_organization_runtime
    org_id = "org-summary-ready-wake"
    manager, leader = await _seed_two_team_org(runtime, agents, session_id, org_id)
    assert (
        await manager.create_task(
            task_id="summary-root",
            title="Summary root",
            description="Integrate specialist results.",
            required_capabilities=["coordination"],
            created_by=OrgTaskCreator(creator_type="client", creator_id="client", organization_id=org_id),
        )
    ).ok
    assert (await manager.claim_task(task_id="summary-root", team_id="team-a")).ok
    await _select_summary_aggregation(manager, root_task_id="summary-root", leader=leader)
    await _create_claimed_child(manager, creator=leader, parent_id="summary-root", child_id="source")
    assert (await manager.complete_task(task_id="source", team_id="team-b", output_abstract="Result")).ok
    assert (
        await manager.review_task(
            task_id="source", reviewer_team_id="team-a", review_status=OrgTaskReviewStatus.ACCEPTED
        )
    ).ok

    turns = _capture_org_turns(runtime)
    await _emit_team_task_event(
        agents,
        session_id,
        org_id,
        OrgTaskReviewedEvent(
            organization_id=org_id,
            team_id="team-a",
            task_id="source",
            review_id="summary-ready-review",
            review_status=OrgTaskReviewStatus.ACCEPTED.value,
        ),
    )
    assert turns[0]["team_name"] == "team-a"
    assert "org_create_summary_execution" in turns[0]["inputs"]["query"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "executor,recipient,completed,expected",
    [("team-b", "team-a", True, True), ("team-b", "team-b", True, False),
     ("team-a", "team-a", True, False), ("team-b", "team-a", False, False)],
)
async def test_delegated_root_completion_wakes_creator_only(
    active_organization_runtime, executor, recipient, completed, expected,
):
    runtime, agents, session_id = active_organization_runtime
    org_id = "org-delegated-root-delivery"
    manager, creator = await _seed_two_team_org(runtime, agents, session_id, org_id)
    assert (await manager.create_task(
        task_id="direct-root", title="One-line result", description="No child task required",
        created_by=creator, required_capabilities=["analysis"], delegated_to_team_id=executor,
    )).ok
    assert (await manager.start_task(task_id="direct-root", team_id=executor)).ok
    assert (await manager.set_root_aggregation_mode(
        task_id="direct-root", team_id=executor, leader_id=f"leader-{executor}",
        aggregation_mode=OrgTaskAggregationMode.HIERARCHICAL,
    )).ok
    if completed:
        assert (await manager.complete_task(
            task_id="direct-root", team_id=executor, output_abstract="P05-QUICK-12: 12",
        )).ok
    turns = _capture_org_turns(runtime)
    await _emit_team_task_event(
        agents, session_id, org_id,
        OrgTaskCompletedEvent(organization_id=org_id, team_id=executor, task_id="direct-root"),
        team_id=recipient,
    )
    assert len(turns) == int(expected)
    if expected:
        assert turns[0]["team_name"] == "team-a"
        assert turns[0]["inputs"]["_org_relay_source"] == "org_root_delivery"
        prompt = turns[0]["inputs"]["query"]
        assert "direct-root" in prompt
        assert "org_view_tasks" in prompt
        assert "output_abstract" in prompt


async def _prepare_durable_root(active_organization_runtime):
    runtime, agents, session_id = active_organization_runtime
    manager, creator = await _seed_two_team_org(runtime, agents, session_id, "org-root-durable")
    assert (await manager.create_task(
        task_id="durable-root", title="One-line result", description="A delegated root",
        created_by=creator, required_capabilities=["analysis"], delegated_to_team_id="team-b",
    )).ok
    assert (await manager.start_task(task_id="durable-root", team_id="team-b")).ok
    assert (await manager.set_root_aggregation_mode(
        task_id="durable-root", team_id="team-b", leader_id="leader-team-b",
        aggregation_mode=OrgTaskAggregationMode.HIERARCHICAL,
    )).ok
    return runtime, agents, session_id, manager


@pytest.mark.asyncio
@pytest.mark.parametrize("acknowledged,legacy,scheduled", [
    (False, False, False), (False, False, True), (False, True, False), (True, False, False),
])
async def test_delegated_root_delivery_survives_rebind(
    active_organization_runtime, acknowledged, legacy, scheduled,
):
    runtime, agents, session_id, manager = await _prepare_durable_root(active_organization_runtime)
    assert (await manager.complete_task(
        task_id="durable-root", team_id="team-b", output_abstract="Saved root output",
    )).ok
    service = agents["team-a"].team_backend.org_message_service
    notices = await service.list_leader_messages(team_id="team-a", unread_only=True)
    assert len(notices) == 1
    notice = notices[0]
    assert notice["metadata"]["kind"] == "root_completed"
    if scheduled:
        turns = _capture_org_turns(runtime)
        await _emit_team_task_event(agents, session_id, "org-root-durable", OrgTaskCompletedEvent(
            organization_id="org-root-durable", team_id="team-b", task_id="durable-root",
        ))
        assert len(turns) == 1
    if legacy:
        # Simulate a root completed by the pre-notification implementation.
        await service.purge_organization()
    if acknowledged:
        assert (await service.ack_leader_message(
            message_id=notice["message_id"], team_id="team-a", leader_id="leader-team-a",
            handling_result="Delivered saved output",
        )).ok
    # No TASK_COMPLETED event is delivered; restart drops all queued memory.
    runtime._scheduled_leader_messages.clear()
    turns = await _rebind_owner_after_clear(runtime, agents, session_id)
    assert len(turns) == (0 if acknowledged else 1)
    if not acknowledged:
        assert turns[0]["inputs"]["_org_relay_source"] == "org_root_delivery"
        assert notice["message_id"] in turns[0]["inputs"]["query"]
        assert "org_ack_leader_message" in turns[0]["inputs"]["query"]
    # Rebinding must neither create a second notice nor discard its receipt.
    assert len(await service.list_leader_messages(team_id="team-a")) == 1


@pytest.mark.asyncio
async def test_root_completion_and_notice_rollback_together(active_organization_runtime, monkeypatch):
    _, agents, _, manager = await _prepare_durable_root(active_organization_runtime)
    stage = manager._stage_root_completion_notice

    async def fail_after_staging(*args):
        await stage(*args)
        raise RuntimeError("simulated transaction failure")

    monkeypatch.setattr(manager, "_stage_root_completion_notice", fail_after_staging)
    with pytest.raises(RuntimeError, match="simulated transaction failure"):
        await manager.complete_task(task_id="durable-root", team_id="team-b", output_abstract="saved output")
    assert (await manager.get_task("durable-root")).status is OrgTaskStatus.IN_PROGRESS
    service = agents["team-a"].team_backend.org_message_service
    assert await service.list_leader_messages(team_id="team-a") == []


@pytest.mark.asyncio
async def test_root_delivery_receipt_survives_database_reopen(tmp_path):
    from openjiuwen.agent_teams.organization.message_service import OrgMessageService

    config = DatabaseConfig(db_type=DatabaseType.SQLITE, connection_string=str(tmp_path / "root-delivery.db"))
    db = TeamDatabase(config)
    try:
        manager = OrgTaskManager(db=db, organization_id="disk-org")
        await manager.ensure_organization()
        for team in ("owner", "executor"):
            await manager.register_leader(team_id=team, leader_id=f"leader-{team}", capabilities=["analysis"])
        creator = OrgTaskCreator(
            creator_type="team_leader", creator_id="leader-owner", team_id="owner", organization_id="disk-org",
        )
        assert (await manager.create_task(
            task_id="disk-root", title="disk root", description="saved result", created_by=creator,
            required_capabilities=["analysis"], delegated_to_team_id="executor",
        )).ok
        assert (await manager.start_task(task_id="disk-root", team_id="executor")).ok
        assert (await manager.set_root_aggregation_mode(
            task_id="disk-root", team_id="executor", leader_id="leader-executor",
            aggregation_mode=OrgTaskAggregationMode.HIERARCHICAL,
        )).ok
        assert (await manager.complete_task(
            task_id="disk-root", team_id="executor", output_abstract="durable result",
        )).ok
    finally:
        await db.close()
    reopened = TeamDatabase(config)
    try:
        recovered = OrgTaskManager(db=reopened, organization_id="disk-org")
        pending = await recovered.ensure_root_completion_notices(team_id="owner")
        assert len(pending) == 1
        service = OrgMessageService(db=reopened, organization_id="disk-org")
        assert (await service.ack_leader_message(
            message_id=pending[0]["message_id"], team_id="owner", leader_id="leader-owner",
        )).ok
    finally:
        await reopened.close()
    acknowledged = TeamDatabase(config)
    try:
        recovered = OrgTaskManager(db=acknowledged, organization_id="disk-org")
        assert await recovered.ensure_root_completion_notices(team_id="owner") == []
    finally:
        await acknowledged.close()


@pytest.mark.asyncio
async def test_completed_child_does_not_schedule_parent_review_turn(active_organization_runtime):
    runtime, agents, session_id = active_organization_runtime
    org_id = "org-completed-no-review-wake"
    manager, leader = await _seed_two_team_org(runtime, agents, session_id, org_id)
    await _create_claimed_parent(manager, org_id=org_id, parent_id="parent")
    await _create_claimed_child(manager, creator=leader, parent_id="parent", child_id="child", claim=False)

    turns = _capture_org_turns(runtime)
    await _emit_team_task_event(
        agents,
        session_id,
        org_id,
        OrgTaskCompletedEvent(
            organization_id=org_id,
            team_id="team-b",
            task_id="child",
        ),
    )
    assert turns == []


@pytest.mark.asyncio
async def test_completed_child_wakes_pending_parent_review(active_organization_runtime):
    """Recover the parent review wake when only the completion event arrives."""
    runtime, agents, session_id = active_organization_runtime
    org_id = "org-completed-review-wake"
    manager, leader = await _seed_two_team_org(runtime, agents, session_id, org_id)
    await _create_claimed_parent(manager, org_id=org_id, parent_id="parent")
    await _create_claimed_child(manager, creator=leader, parent_id="parent", child_id="child")
    assert (
        await manager.complete_task(
            task_id="child",
            team_id="team-b",
            output_abstract="Completed child output.",
        )
    ).ok

    turns = _capture_org_turns(runtime)
    await _emit_team_task_event(
        agents,
        session_id,
        org_id,
        OrgTaskCompletedEvent(
            organization_id=org_id,
            team_id="team-b",
            task_id="child",
        ),
    )

    assert turns[0]["team_name"] == "team-a"
    assert "org_review_task" in turns[0]["inputs"]["query"]


@pytest.mark.asyncio
async def test_created_task_only_wakes_capability_matched_team(active_organization_runtime):
    runtime, agents, session_id = active_organization_runtime
    agents["team-b"].spec.metadata["capabilities"] = ["testing", "unit-test", "api-test"]
    org_id = "org-created-task-filter"
    manager, _ = await _seed_two_team_org(runtime, agents, session_id, org_id)
    await manager.create_task(
        task_id="backend-only",
        title="Backend",
        description="Backend task",
        required_capabilities=["backend", "api"],
        created_by=OrgTaskCreator(
            creator_type="client",
            creator_id="client",
            organization_id=org_id,
        ),
    )

    turns = _capture_org_turns(runtime)
    await _emit_team_task_event(
        agents,
        session_id,
        org_id,
        OrgTaskCreatedEvent(
            organization_id=org_id,
            team_id="team-a",
            task_id="backend-only",
            root_task_id="backend-only",
        ),
        team_id="team-b",
    )
    assert turns == []


@pytest.mark.asyncio
async def test_description_revised_wakes_capability_matched_team(active_organization_runtime):
    runtime, agents, session_id = active_organization_runtime
    agents["team-b"].spec.metadata["capabilities"] = ["legal", "compliance"]
    org_id = "org-revised-claim-wake"
    manager, _ = await _seed_two_team_org(runtime, agents, session_id, org_id)
    await manager.create_task(
        task_id="legal-open",
        title="Legal",
        description="Need a clearer scope before claim.",
        required_capabilities=["legal", "compliance"],
        created_by=OrgTaskCreator(
            creator_type="client",
            creator_id="client",
            organization_id=org_id,
        ),
    )

    turns = _capture_org_turns(runtime)
    await _emit_team_task_event(
        agents,
        session_id,
        org_id,
        OrgTaskDescriptionRevisedEvent(
            organization_id=org_id,
            team_id="team-a",
            task_id="legal-open",
            request_id="org-revision-1",
            description_revision=1,
            deadline_at=1,
        ),
        team_id="team-b",
    )
    worker = runtime._leader_turn_workers.get((session_id, "team-b"))
    if worker is not None:
        await worker

    assert turns[0]["team_name"] == "team-b"
    assert "legal-open" in turns[0]["inputs"]["query"]
    assert "MUST call org_claim_task" in turns[0]["inputs"]["query"]


@pytest.mark.asyncio
async def test_completed_task_rewakes_team_for_matching_open_task(active_organization_runtime):
    runtime, agents, session_id = active_organization_runtime
    agents["team-b"].spec.metadata["capabilities"] = ["testing", "unit-test", "api-test"]
    org_id = "org-rewake-open-task"
    manager, _ = await _seed_two_team_org(runtime, agents, session_id, org_id)
    client = OrgTaskCreator(creator_type="client", creator_id="client", organization_id=org_id)
    await manager.create_task(
        task_id="backend-complete",
        title="Backend",
        description="Backend task",
        required_capabilities=["backend"],
        created_by=client,
    )
    assert (await manager.claim_task(task_id="backend-complete", team_id="team-a")).ok
    await _select_hierarchical_aggregation(manager, root_task_id="backend-complete")
    await manager.create_task(
        task_id="test-open",
        parent_task_id="backend-complete",
        title="Tests",
        description="Tests wait for the backend result.",
        required_capabilities=["testing", "unit-test", "api-test"],
        created_by=OrgTaskCreator(
            creator_type="team_leader",
            creator_id="leader-a",
            organization_id=org_id,
            team_id="team-a",
        ),
    )

    turns = _capture_org_turns(runtime)
    await _emit_team_task_event(
        agents,
        session_id,
        org_id,
        OrgTaskCompletedEvent(
            organization_id=org_id,
            team_id="team-a",
            task_id="backend-complete",
        ),
        team_id="team-b",
    )
    worker = runtime._leader_turn_workers.get((session_id, "team-b"))
    if worker is not None:
        await worker

    assert turns[0]["team_name"] == "team-b"
    prompt = turns[0]["inputs"]["query"]
    assert "test-open" in prompt
    assert "MUST call org_claim_task" in prompt
    assert "org_update_task(action='complete')" in prompt
    assert "Do not wait for another team to fix" in prompt


@pytest.mark.asyncio
async def test_owner_can_dissolve_organization_and_recreate_it(active_organization_runtime):
    runtime, agents, session_id = active_organization_runtime
    agents["team-a"].spec.metadata["agent_group_name"] = "owner-group"
    teammate = FakeAgent(agents["team-a"].team_backend)
    agents["team-a"].spawn_manager = SimpleNamespace(spawned_handles={"member": SimpleNamespace(agent_ref=teammate)})
    await runtime.create_organization(
        organization_id="org-dissolve",
        owner_team_id="team-a",
        session_id=session_id,
    )
    await runtime.invite_team(
        organization_id="org-dissolve",
        inviter_team_id="team-a",
        target_team_id="team-b",
        session_id=session_id,
    )
    manager = agents["team-a"].team_backend.org_task_manager
    await manager.create_task(
        task_id="dissolve-task",
        title="Temporary task",
        description="This row must be removed.",
        required_capabilities=["cleanup"],
        created_by=OrgTaskCreator(
            creator_type="client",
            creator_id="client",
            organization_id="org-dissolve",
        ),
    )

    result = await runtime.dissolve_organization(
        organization_id="org-dissolve",
        owner_team_id="team-a",
        session_id=session_id,
    )

    assert result["deleted"]["organization"] == 1
    assert result["deleted"]["tasks"] == 1
    assert agents["team-a"].team_backend.org_task_manager is None
    assert agents["team-b"].team_backend.org_task_manager is None
    for agent in (agents["team-a"], agents["team-b"], teammate):
        assert "organization_id" not in agent.spec.metadata
        assert "organization_session_id" not in agent.spec.metadata
        assert agent.spec.metadata["capabilities"] == ["analysis"]
    assert agents["team-a"].spec.metadata["agent_group_name"] == "owner-group"
    assert "organization_owner_lifecycle" not in agents["team-a"].harness.system_prompt_builder.sections
    assert "org_view_tasks" not in {tool.card.name for tool in agents["team-a"].harness.tools}
    assert await manager.get_organization() is None

    recreated = await runtime.create_organization(
        organization_id="org-dissolve",
        owner_team_id="team-a",
        session_id=session_id,
    )
    assert recreated.organization_id == "org-dissolve"
    assert agents["team-a"].spec.metadata["organization_id"] == "org-dissolve"


@pytest.mark.asyncio
async def test_dissolve_from_own_leader_turn_completes_teardown(active_organization_runtime):
    """The owner leader dissolving mid-turn must not cancel its own turn task."""
    runtime, agents, session_id = active_organization_runtime
    await runtime.create_organization(
        organization_id="org-dissolve-turn",
        owner_team_id="team-a",
        session_id=session_id,
    )
    await runtime.invite_team(
        organization_id="org-dissolve-turn",
        inviter_team_id="team-a",
        target_team_id="team-b",
        session_id=session_id,
    )
    manager = agents["team-a"].team_backend.org_task_manager
    await manager.create_task(
        task_id="dissolve-turn-task",
        title="Temporary task",
        description="This row must be removed.",
        required_capabilities=["cleanup"],
        created_by=OrgTaskCreator(
            creator_type="client",
            creator_id="client",
            organization_id="org-dissolve-turn",
        ),
    )

    outcome = {}

    async def turn(**kwargs):
        try:
            await runtime.dissolve_organization(
                organization_id="org-dissolve-turn",
                owner_team_id="team-a",
                session_id=session_id,
            )
            outcome["dissolved"] = True
        except asyncio.CancelledError:
            outcome["self_cancelled"] = True
        return True

    runtime._team_runtime_manager.run_organization_turn = turn
    runtime._schedule_leader_turn(team_id="team-a", session_id=session_id, prompt="dissolve the organization")
    await asyncio.gather(*list(runtime._leader_turn_workers.values()))

    assert outcome == {"dissolved": True}
    assert await manager.get_organization() is None
    assert agents["team-a"].team_backend.org_task_manager is None
    assert agents["team-b"].team_backend.org_task_manager is None


async def _seed_foreign_org_row(agents, *, organization_id: str, owner_team_id: str) -> None:
    """Persist an org_info row as if a team from another session created it."""
    backend = agents["team-a"].team_backend
    manager = get_process_org_manager(
        organization_id=organization_id,
        db=backend.db,
        messager=backend.messager,
        session_id="session-old",
    )
    await manager.initialize(
        metadata={
            "owner_team_id": owner_team_id,
            "owner_leader_id": f"leader-{owner_team_id}",
            "session_id": "session-old",
        }
    )


@pytest.mark.asyncio
async def test_create_organization_reassigns_id_from_inactive_owner(active_organization_runtime):
    runtime, agents, session_id = active_organization_runtime
    await _seed_foreign_org_row(agents, organization_id="org-reuse", owner_team_id="team-gone")

    created = await runtime.create_organization(
        organization_id="org-reuse",
        owner_team_id="team-a",
        session_id=session_id,
    )

    assert created.organization_id == "org-reuse-2"
    assert created.owner_team_id == "team-a"
    assert agents["team-a"].team_backend.org_task_manager.organization_id == "org-reuse-2"
    stale = await get_process_org_manager(
        organization_id="org-reuse",
        db=agents["team-a"].team_backend.db,
        messager=agents["team-a"].team_backend.messager,
        session_id=session_id,
    ).get_organization()
    assert stale is not None
    assert stale.owner_team_id == "team-gone"


@pytest.mark.asyncio
async def test_create_organization_suffix_skips_taken_candidates(active_organization_runtime):
    runtime, agents, session_id = active_organization_runtime
    await _seed_foreign_org_row(agents, organization_id="org-crowded", owner_team_id="team-gone")
    await _seed_foreign_org_row(agents, organization_id="org-crowded-2", owner_team_id="team-also-gone")

    created = await runtime.create_organization(
        organization_id="org-crowded",
        owner_team_id="team-a",
        session_id=session_id,
    )

    assert created.organization_id == "org-crowded-3"
    assert created.owner_team_id == "team-a"


@pytest.mark.asyncio
async def test_create_organization_still_conflicts_with_live_same_session_owner(active_organization_runtime):
    runtime, agents, session_id = active_organization_runtime
    await runtime.create_organization(
        organization_id="org-live",
        owner_team_id="team-b",
        session_id=session_id,
    )

    with pytest.raises(ValueError, match="organization already belongs to team: team-b"):
        await runtime.create_organization(
            organization_id="org-live",
            owner_team_id="team-a",
            session_id=session_id,
        )
    assert agents["team-a"].team_backend.org_task_manager is None


@pytest.mark.asyncio
async def test_org_create_organization_tool_reports_reassigned_id(active_organization_runtime):
    runtime, agents, session_id = active_organization_runtime
    await _seed_foreign_org_row(agents, organization_id="org-tool-reuse", owner_team_id="team-gone")
    await runtime.ensure_control_tools(agents["team-a"], session_id=session_id)
    owner_tools = {tool.card.name: tool for tool in agents["team-a"].harness.tools}

    created = await owner_tools["org_create_organization"].invoke({"organization_id": "org-tool-reuse"})

    assert created.success
    assert created.data["organization_id"] == "org-tool-reuse-2"
    assert created.data["requested_organization_id"] == "org-tool-reuse"
    assert "org-tool-reuse-2" in created.data["note"]
    assert agents["team-a"].team_backend.org_task_manager.organization_id == "org-tool-reuse-2"


@pytest.mark.asyncio
async def test_non_owner_cannot_dissolve_organization_even_without_bindings(active_organization_runtime):
    runtime, agents, session_id = active_organization_runtime
    await runtime.create_organization(
        organization_id="org-dissolve-guard",
        owner_team_id="team-a",
        session_id=session_id,
    )
    await runtime.invite_team(
        organization_id="org-dissolve-guard",
        inviter_team_id="team-a",
        target_team_id="team-b",
        session_id=session_id,
    )
    runtime._team_organizations.clear()

    with pytest.raises(ValueError, match="only the organization owner team can dissolve an organization"):
        await runtime.dissolve_organization(
            organization_id="org-dissolve-guard",
            owner_team_id="team-b",
            session_id=session_id,
        )

    manager = agents["team-a"].team_backend.org_task_manager
    assert manager is not None
    assert (await manager.get_organization()) is not None


@pytest.mark.asyncio
async def test_drain_leader_turns_drops_stale_open_claim(active_organization_runtime):
    """A queued claim wake must not run after another turn completed the task."""
    org_runtime, agents, session_id = active_organization_runtime
    manager, _ = await _seed_two_team_org(
        org_runtime,
        agents,
        session_id,
        "org-stale-open-claim",
    )
    created = await manager.create_task(
        task_id="stale-open-claim",
        title="Stale claim",
        description="Complete before the queued claim turn runs.",
        required_capabilities=["stale-test"],
        created_by=OrgTaskCreator(
            creator_type="client",
            creator_id="client",
            organization_id=manager.organization_id,
        ),
    )
    assert created.ok
    assert (await manager.claim_task(task_id="stale-open-claim", team_id="team-a")).ok
    assert (
        await manager.set_root_aggregation_mode(
            task_id="stale-open-claim",
            team_id="team-a",
            leader_id="leader-team-a",
            aggregation_mode=OrgTaskAggregationMode.HIERARCHICAL,
        )
    ).ok
    assert (await manager.start_task(task_id="stale-open-claim", team_id="team-a")).ok
    assert (await manager.complete_task(task_id="stale-open-claim", team_id="team-a")).ok

    turns = []

    async def run_organization_turn(**kwargs):
        turns.append(kwargs)
        return True

    org_runtime._team_runtime_manager.run_organization_turn = run_organization_turn
    entry = await org_runtime._team_runtime_manager.pool.get("team-a")
    entry.state = RuntimeState.PAUSED
    key = (session_id, "team-a")
    org_runtime._leader_turn_queues[key] = deque(
        [{"query": "Claim stale-open-claim", "_org_open_claim_task_id": "stale-open-claim"}]
    )

    await org_runtime._drain_leader_turns("team-a", session_id)

    assert turns == []
    assert key not in org_runtime._leader_turn_queues
    assert key not in org_runtime._leader_turn_workers


@pytest.mark.asyncio
async def test_drain_leader_turns_drops_stale_owner_wakes_after_summary_handoff(
    active_organization_runtime, monkeypatch
):
    """Old claim/review/ready wakes must not restart an Owner after Summary handoff."""
    org_runtime, agents, session_id = active_organization_runtime
    manager, _ = await _seed_two_team_org(org_runtime, agents, session_id, "org-summary-stale-wakes")
    root = SimpleNamespace(
        status=OrgTaskStatus.IN_PROGRESS,
        parent_task_id=None,
        aggregation=SimpleNamespace(mode=OrgTaskAggregationMode.SUMMARY_TEAM, summary_task_id="summary-task"),
    )
    tasks = {"root-task": root}

    async def get_task(task_id):
        return tasks.get(task_id)

    async def get_task_review(task_id):
        return SimpleNamespace(review_status=OrgTaskReviewStatus.ACCEPTED)

    monkeypatch.setattr(manager, "get_task", get_task)
    monkeypatch.setattr(manager, "get_task_review", get_task_review)
    entry = await org_runtime._team_runtime_manager.pool.get("team-a")
    entry.state = RuntimeState.PAUSED
    turns = []

    async def run_organization_turn(**kwargs):
        turns.append(kwargs["inputs"]["query"])
        return True

    org_runtime._team_runtime_manager.run_organization_turn = run_organization_turn
    key = (session_id, "team-a")
    org_runtime._leader_turn_queues[key] = deque(
        [
            {"query": "old claim", "_org_claimed_task_id": "root-task"},
            {"query": "old review", "_org_review_task_id": "child-task"},
            {"query": "old ready", "_org_ready_parent_task_id": "root-task"},
            {"query": "deliver summary", "_org_relay_source": "org_root_delivery"},
        ]
    )

    await org_runtime._drain_leader_turns("team-a", session_id)

    assert turns == ["deliver summary"]


@pytest.mark.asyncio
async def test_drain_leader_turns_keeps_pending_review(active_organization_runtime, monkeypatch):
    """Stale-review filtering must not discard a review that still needs a verdict."""
    org_runtime, agents, session_id = active_organization_runtime
    manager, _ = await _seed_two_team_org(org_runtime, agents, session_id, "org-pending-review-wake")

    async def get_task_review(task_id):
        return SimpleNamespace(review_status=OrgTaskReviewStatus.PENDING)

    monkeypatch.setattr(manager, "get_task_review", get_task_review)
    entry = await org_runtime._team_runtime_manager.pool.get("team-a")
    entry.state = RuntimeState.PAUSED
    turns = []

    async def run_organization_turn(**kwargs):
        turns.append(kwargs["inputs"]["query"])
        return True

    org_runtime._team_runtime_manager.run_organization_turn = run_organization_turn
    org_runtime._leader_turn_queues[(session_id, "team-a")] = deque(
        [
            {"query": "review pending child", "_org_review_task_id": "child-task"},
        ]
    )

    await org_runtime._drain_leader_turns("team-a", session_id)

    assert turns == ["review pending child"]


def _patch_review_wake_timing(monkeypatch) -> None:
    monkeypatch.setattr(
        "openjiuwen.agent_teams.organization.runtime._REVIEW_PROMPT_DELIVERY_TIMEOUT_SECONDS",
        0.05,
    )
    monkeypatch.setattr(
        "openjiuwen.agent_teams.organization.runtime._REVIEW_WAKE_RETRY_DELAY_SECONDS",
        0,
    )


def _queue_paused_review(org_runtime, session_id, *, query: str = "review pending child") -> tuple:
    review_key = (session_id, "team-a", "child-task")
    org_runtime._scheduled_parent_reviews.add(review_key)
    org_runtime._leader_turn_queues[(session_id, "team-a")] = deque(
        [
            {
                "query": query,
                "_org_review_task_id": "child-task",
                "_org_review_key": review_key,
            },
        ]
    )
    return review_key


@pytest.mark.asyncio
async def test_drain_leader_turns_retries_when_the_review_prompt_is_not_delivered(
    active_organization_runtime, monkeypatch
):
    """A review that never reaches the leader is cancelled and queued once more."""
    org_runtime, _agents, session_id = active_organization_runtime
    _patch_review_wake_timing(monkeypatch)
    entry = await org_runtime._team_runtime_manager.pool.get("team-a")
    entry.state = RuntimeState.PAUSED
    review_key = _queue_paused_review(org_runtime, session_id)
    turns = []
    cancelled = []

    async def run_organization_turn(**kwargs):
        turns.append(kwargs["inputs"]["query"])
        if len(turns) == 2:
            assert review_key in org_runtime._scheduled_parent_reviews
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        return True

    org_runtime._team_runtime_manager.run_organization_turn = run_organization_turn

    await org_runtime._drain_leader_turns("team-a", session_id)

    assert turns == ["review pending child", "review pending child"]
    assert cancelled == [True, True]
    assert review_key not in org_runtime._scheduled_parent_reviews
    assert not org_runtime._leader_turn_queues.get((session_id, "team-a"))


@pytest.mark.asyncio
async def test_drain_leader_turns_retries_once_when_the_review_stays_pending(
    active_organization_runtime, monkeypatch
):
    """A finished review turn with no verdict is woken once more, then dropped."""
    org_runtime, agents, session_id = active_organization_runtime
    manager, _ = await _seed_two_team_org(org_runtime, agents, session_id, "org-review-retry")
    _patch_review_wake_timing(monkeypatch)

    async def get_task_review(_task_id):
        return SimpleNamespace(review_status=OrgTaskReviewStatus.PENDING)

    monkeypatch.setattr(manager, "get_task_review", get_task_review)
    entry = await org_runtime._team_runtime_manager.pool.get("team-a")
    entry.state = RuntimeState.PAUSED
    review_key = _queue_paused_review(org_runtime, session_id)
    turns = []

    async def run_organization_turn(**kwargs):
        turns.append(kwargs["inputs"]["query"])
        if len(turns) == 2:
            assert review_key in org_runtime._scheduled_parent_reviews
        return True

    org_runtime._team_runtime_manager.run_organization_turn = run_organization_turn

    await org_runtime._drain_leader_turns("team-a", session_id)

    assert turns == ["review pending child", "review pending child"]
    assert review_key not in org_runtime._scheduled_parent_reviews


@pytest.mark.asyncio
async def test_drain_leader_turns_drops_a_review_after_it_is_accepted(
    active_organization_runtime, monkeypatch
):
    org_runtime, agents, session_id = active_organization_runtime
    manager, _ = await _seed_two_team_org(org_runtime, agents, session_id, "org-review-accepted")
    _patch_review_wake_timing(monkeypatch)
    verdict = {"status": OrgTaskReviewStatus.PENDING}

    async def get_task_review(_task_id):
        return SimpleNamespace(review_status=verdict["status"])

    monkeypatch.setattr(manager, "get_task_review", get_task_review)
    entry = await org_runtime._team_runtime_manager.pool.get("team-a")
    entry.state = RuntimeState.PAUSED
    review_key = _queue_paused_review(org_runtime, session_id)
    turns = []

    async def run_organization_turn(**kwargs):
        turns.append(kwargs["inputs"]["query"])
        verdict["status"] = OrgTaskReviewStatus.ACCEPTED
        return True

    org_runtime._team_runtime_manager.run_organization_turn = run_organization_turn

    await org_runtime._drain_leader_turns("team-a", session_id)

    assert turns == ["review pending child"]
    assert review_key not in org_runtime._scheduled_parent_reviews


@pytest.mark.asyncio
async def test_drain_leader_turns_waits_out_a_delivered_review(active_organization_runtime, monkeypatch):
    """Once the review sentence is delivered, the short timeout does not cut the turn."""
    org_runtime, _agents, session_id = active_organization_runtime
    _patch_review_wake_timing(monkeypatch)
    entry = await org_runtime._team_runtime_manager.pool.get("team-a")
    entry.state = RuntimeState.PAUSED
    review_key = _queue_paused_review(org_runtime, session_id, query="review delivered child")
    turns = []

    async def run_organization_turn(**kwargs):
        entry.agent.note_user_input_delivered()
        await asyncio.sleep(0.15)
        turns.append(kwargs["inputs"]["query"])
        return True

    org_runtime._team_runtime_manager.run_organization_turn = run_organization_turn

    await org_runtime._drain_leader_turns("team-a", session_id)

    assert turns == ["review delivered child"]
    assert review_key not in org_runtime._scheduled_parent_reviews


@pytest.mark.asyncio
async def test_drain_leader_turns_waits_until_running_team_pauses(active_organization_runtime, monkeypatch):
    org_runtime, _agents, session_id = active_organization_runtime
    sleep_calls: list[float] = []

    async def record_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)
        if len(sleep_calls) == 3:
            entry.state = RuntimeState.PAUSED

    monkeypatch.setattr(asyncio, "sleep", record_sleep)

    entry = await org_runtime._team_runtime_manager.pool.get("team-a")
    entry.state = RuntimeState.RUNNING
    turns = []

    async def run_organization_turn(**kwargs):
        turns.append(kwargs)
        return True

    org_runtime._team_runtime_manager.run_organization_turn = run_organization_turn

    key = (session_id, "team-a")
    org_runtime._leader_turn_queues[key] = deque([{"query": "queued turn"}])
    await org_runtime._drain_leader_turns("team-a", session_id)

    assert turns == [
        {
            "team_name": "team-a",
            "session_id": session_id,
            "inputs": {"query": "queued turn"},
        }
    ]
    assert key not in org_runtime._leader_turn_queues
    assert key not in org_runtime._leader_turn_workers
    assert len(sleep_calls) == 3


@pytest.mark.asyncio
async def test_summary_delivery_wakes_running_root_leader(active_organization_runtime, monkeypatch):
    """A live Owner stream receives the final-delivery prompt without waiting for pause."""
    org_runtime, _agents, session_id = active_organization_runtime

    async def settled(_entry) -> bool:
        return True

    monkeypatch.setattr(org_runtime, "_team_is_idle_settled_for_org_wake", settled)
    entry = await org_runtime._team_runtime_manager.pool.get("team-a")
    entry.state = RuntimeState.RUNNING
    sent = []

    async def interact(prompt, **kwargs):
        sent.append((prompt, kwargs))
        return SimpleNamespace(ok=True)

    org_runtime._team_runtime_manager.interact = interact
    key = (session_id, "team-a")
    message_key = (session_id, "team-a", "message-1")
    org_runtime._scheduled_leader_messages.add(message_key)
    org_runtime._leader_turn_queues[key] = deque(
        [
            {
                "query": "Verify and deliver the final report",
                "_org_message_key": message_key,
                "_org_relay_source": "org_root_delivery",
            }
        ]
    )

    await org_runtime._drain_leader_turns("team-a", session_id)

    assert sent == [
        (
            "Verify and deliver the final report",
            {"team_name": "team-a", "session_id": session_id},
        )
    ]
    assert message_key not in org_runtime._scheduled_leader_messages
    assert key not in org_runtime._leader_turn_queues


@pytest.mark.asyncio
async def test_drain_leader_turns_delivers_via_interact_when_running_idle(active_organization_runtime, monkeypatch):
    """Idle RUNNING leaders get org wakes on the open stream, not a new turn."""
    org_runtime, _agents, session_id = active_organization_runtime
    sleep_calls: list[float] = []
    interact_calls: list[tuple[object, str, str]] = []
    turns: list[dict] = []

    async def record_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    async def fake_interact(payload, *, team_name: str, session_id: str):
        interact_calls.append((payload, team_name, session_id))
        from openjiuwen.agent_teams.interaction.payload import DeliverResult

        return DeliverResult.success(None)

    async def run_organization_turn(**kwargs):
        turns.append(kwargs)
        return True

    async def settled(_entry) -> bool:
        return True

    monkeypatch.setattr(asyncio, "sleep", record_sleep)
    monkeypatch.setattr(
        org_runtime,
        "_team_is_idle_settled_for_org_wake",
        settled,
    )
    org_runtime._team_runtime_manager.interact = fake_interact
    org_runtime._team_runtime_manager.run_organization_turn = run_organization_turn

    entry = await org_runtime._team_runtime_manager.pool.get("team-a")
    entry.state = RuntimeState.RUNNING

    key = (session_id, "team-a")
    org_runtime._leader_turn_queues[key] = deque([{"query": "unclaimed revision wake"}])
    await org_runtime._drain_leader_turns("team-a", session_id)

    assert interact_calls == [("unclaimed revision wake", "team-a", session_id)]
    assert turns == []
    assert sleep_calls == []
    assert key not in org_runtime._leader_turn_queues
    assert key not in org_runtime._leader_turn_workers


def test_aggregation_guidance_is_shared_by_system_prompt_and_update_tool():
    """Keep mode selection consistent across language and tool entry points."""
    from openjiuwen.agent_teams.prompts.loader import load_template
    from openjiuwen.agent_teams.organization.runtime import _ORG_COLLABORATION_PROMPT

    guidance = {
        language: str(load_template("org_root_aggregation", language).content).strip()
        for language in ("cn", "en")
    }
    for language in ("cn", "en"):
        assert guidance[language] in _ORG_COLLABORATION_PROMPT[language]
    tool = OrgUpdateTaskTool(SimpleNamespace(), "owner", "leader")
    assert guidance["en"] in tool.card.description
    assert "must choose SUMMARY_TEAM" in tool.card.description
    assert "no specialist Team is responsible for the complete root deliverable" in tool.card.description
    assert "不存在承担完整根交付的专业团队，且" in guidance["cn"]
    assert "the output is short, the task is small" in tool.card.description
    assert "time or overhead can be reduced" in tool.card.description
    assert "Choose HIERARCHICAL only" in tool.card.description
    assert "its final output itself satisfies the root" in tool.card.description
    assert guidance["en"].index("must choose SUMMARY_TEAM") < guidance["en"].index(
        "Choose HIERARCHICAL only"
    )
    assert guidance["cn"].index("必须选择 SUMMARY_TEAM") < guidance["cn"].index(
        "才选择 HIERARCHICAL"
    )
    mode_description = tool.card.input_params["properties"]["aggregation_mode"]["description"]
    assert "no specialist Team is responsible for the complete root deliverable" in mode_description
    assert "parallel independent domain conclusions" in mode_description
    assert "regardless of length, time, overhead or conflicts" in mode_description
    assert "Owner compilation alone does not qualify" in mode_description
    for text in guidance.values():
        assert "PPT" not in text
        assert "例如" not in text
        assert "such as" not in text


@pytest.mark.asyncio
async def test_hierarchical_root_accepts_multiple_inputs_and_a_specialist_deliverable(org_manager):
    """Several input Teams can feed one final specialist without a Summary Execution."""
    manager, _ = org_manager
    for team in ("team-a", "content-team", "design-team", "ppt-team"):
        await manager.register_leader(team_id=team, leader_id=f"leader-{team}")
    await _create_claimed_parent(manager, org_id="org-1", parent_id="ppt-root")
    _, leader = _org1_creators()
    for task_id, team, result in (
        ("content", "content-team", "Accepted page content"),
        ("design", "design-team", "Accepted design specification"),
        ("presentation", "ppt-team", "Finished presentation integrating content and design"),
    ):
        created = await manager.create_task(
            task_id=task_id,
            parent_task_id="ppt-root",
            title=task_id,
            description=result,
            required_capabilities=["presentation"],
            delegated_to_team_id=team,
            created_by=leader,
        )
        assert created.ok
        assert (await manager.complete_task(task_id=task_id, team_id=team, output_abstract=result)).ok
        assert (await manager.review_task(
            task_id=task_id, reviewer_team_id="team-a", review_status=OrgTaskReviewStatus.ACCEPTED,
        )).ok
    completed = await manager.complete_task(
        task_id="ppt-root", team_id="team-a",
        output_context={"description": "Accepted presentation", "result_uri": "/artifacts/resume.pptx"},
    )
    assert completed.ok
    assert completed.task.status is OrgTaskStatus.COMPLETED
    assert completed.task.aggregation.mode is OrgTaskAggregationMode.HIERARCHICAL
    assert completed.task.aggregation.summary_task_id is None
    assert completed.task.output_context.result_uri == "/artifacts/resume.pptx"


@pytest.mark.asyncio
async def test_drain_leader_turns_keeps_group_chat_mode(active_organization_runtime, monkeypatch):
    """A group-chat leader receives the org wake without a team-mode interact."""
    org_runtime, agents, session_id = active_organization_runtime
    delivered: list[tuple[str, str, str]] = []
    interact_calls: list[object] = []

    async def deliver(query, *, team_name: str, session_id: str):
        delivered.append((query, team_name, session_id))
        from openjiuwen.agent_teams.interaction.payload import DeliverResult

        return DeliverResult.success(None)

    async def interact(*_args, **_kwargs):
        interact_calls.append(_args)
        from openjiuwen.agent_teams.interaction.payload import DeliverResult

        return DeliverResult.failure("conversation_mode_mismatch")

    async def settled(_entry) -> bool:
        return True

    agents["team-a"].team_backend.conversation_mode = "group_chat"
    monkeypatch.setattr(org_runtime, "_team_is_idle_settled_for_org_wake", settled)
    org_runtime._team_runtime_manager.deliver_organization_prompt = deliver
    org_runtime._team_runtime_manager.interact = interact

    entry = await org_runtime._team_runtime_manager.pool.get("team-a")
    entry.state = RuntimeState.RUNNING
    key = (session_id, "team-a")
    org_runtime._leader_turn_queues[key] = deque([{"query": "review the business result"}])
    await org_runtime._drain_leader_turns("team-a", session_id)

    assert delivered == [("review the business result", "team-a", session_id)]
    assert interact_calls == []
    assert key not in org_runtime._leader_turn_queues


@pytest.mark.asyncio
async def test_drain_leader_turns_drops_mode_mismatch(active_organization_runtime, monkeypatch):
    """A permanent mode rejection does not park the wake for another identical try."""
    org_runtime, _agents, session_id = active_organization_runtime

    async def interact(*_args, **_kwargs):
        from openjiuwen.agent_teams.interaction.payload import DeliverResult

        return DeliverResult.failure("conversation_mode_mismatch")

    async def settled(_entry) -> bool:
        return True

    monkeypatch.setattr(org_runtime, "_team_is_idle_settled_for_org_wake", settled)
    org_runtime._team_runtime_manager.interact = interact
    entry = await org_runtime._team_runtime_manager.pool.get("team-a")
    entry.state = RuntimeState.RUNNING
    key = (session_id, "team-a")
    org_runtime._leader_turn_queues[key] = deque([{"query": "review the business result"}])
    await org_runtime._drain_leader_turns("team-a", session_id)

    assert key not in org_runtime._leader_turn_queues
    assert key not in org_runtime._leader_turn_workers


@pytest.mark.asyncio
async def test_release_membership_keeps_tasks_and_team_context(active_organization_runtime):
    org_runtime, agents, session_id = active_organization_runtime
    manager, _leader = await _seed_two_team_org(
        org_runtime, agents, session_id, "org-keep"
    )
    created = await manager.create_task(
        task_id="root-keep",
        title="kept output",
        description="the child result stays after membership is released",
        required_capabilities=["coordination"],
        created_by=OrgTaskCreator(
            creator_type="client",
            creator_id="client",
            organization_id="org-keep",
        ),
    )
    assert created.ok
    agents["team-a"].kept_context = "private notes"
    stops = []

    class _Launcher:
        async def stop(self, **kwargs):
            stops.append(kwargs)

    org_runtime._expert_team_launcher = _Launcher()
    org_runtime._summary_team_launcher = _Launcher()

    await org_runtime.release_membership(
        organization_id="org-keep",
        owner_team_id="team-a",
        session_id=session_id,
    )

    kept = await manager.get_task("root-keep")
    organization = await manager.get_organization()
    assert kept is not None
    assert kept.title == "kept output"
    assert organization is not None
    assert organization.owner_team_id is None
    assert organization.leaders == []
    assert agents["team-a"].kept_context == "private notes"
    assert agents["team-a"].team_backend.org_task_manager is None
    assert agents["team-b"].team_backend.org_task_manager is None
    assert await org_runtime._team_runtime_manager.pool.get("team-a") is not None
    assert await org_runtime._team_runtime_manager.pool.get("team-b") is not None
    assert stops == []

    rebound = await org_runtime.create_organization(
        organization_id="org-keep",
        owner_team_id="team-c",
        session_id=session_id,
    )
    assert rebound.owner_team_id == "team-c"
    assert (await manager.get_task("root-keep")).title == "kept output"
