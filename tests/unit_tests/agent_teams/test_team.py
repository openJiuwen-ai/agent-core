# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for AgentTeam module"""

import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import (
    AsyncMock,
    patch,
)

import pytest
import pytest_asyncio

from openjiuwen.agent_teams.agent.agent_configurator import _validate_member_worktree_isolation
from openjiuwen.agent_teams.context import (
    reset_session_id,
    set_session_id,
)
from openjiuwen.agent_teams.messager import Messager
from openjiuwen.agent_teams.schema.blueprint import TeamAgentSpec
from openjiuwen.agent_teams.schema.events import TeamEvent
from openjiuwen.agent_teams.schema.status import (
    ExecutionStatus,
    MemberMode,
    MemberStatus,
    TaskStatus,
)
from openjiuwen.agent_teams.schema.team import (
    TeamRole,
    TeamRuntimeContext,
    TeamSpec,
)
from openjiuwen.agent_teams.tools.database import (
    DatabaseConfig,
    DatabaseType,
    Team,
    TeamDatabase,
    TeamMember,
)
from openjiuwen.agent_teams.tools.team import (
    TeamBackend,
)
from openjiuwen.core.single_agent.schema.agent_card import AgentCard


@pytest.fixture
def db_config():
    """Provide in-memory database config for testing"""
    return DatabaseConfig(db_type=DatabaseType.SQLITE, connection_string=":memory:")


@pytest_asyncio.fixture
async def db(db_config):
    """Provide initialized database instance"""
    token = set_session_id("session_id")
    database = TeamDatabase(db_config)
    try:
        await database.initialize()
        yield database
    finally:
        reset_session_id(token)
        await database.close()


@pytest_asyncio.fixture
async def message_bus():
    """Provide Messager mock instance for testing"""
    bus = AsyncMock(spec=Messager)
    yield bus


@pytest_asyncio.fixture
async def agent_team(db, message_bus):
    """Provide initialized AgentTeam instance"""
    team_id = "test_team"
    await db.team.create_team(team_name=team_id, display_name="Test Team", leader_member_name="leader1")
    return TeamBackend(team_name=team_id, member_name="leader1", db=db, messager=message_bus, is_leader=True)


@pytest.fixture
def sample_agent_card():
    """Provide sample AgentCard for testing"""
    return AgentCard(name="TestAgent", description="A test agent", version="1.0.0")


class TestAgentTeamInit:
    """Test AgentTeam initialization"""

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_agent_team_init(self, agent_team):
        """Test AgentTeam initialization"""
        assert agent_team.team_name == "test_team"
        assert agent_team.member_name == "leader1"
        assert agent_team.task_manager is not None

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_agent_team_with_optional_fields(self, db, message_bus):
        """Test AgentTeam with optional description and prompt"""
        await db.team.create_team(
            team_name="team_with_optional",
            display_name="Optional Team",
            leader_member_name="leader1",
            desc="Team description",
            prompt="Team prompt",
        )
        team = TeamBackend(
            team_name="team_with_optional", member_name="leader1", db=db, messager=message_bus, is_leader=True
        )

        team_info = await team.get_team_info()
        assert team_info.desc == "Team description"
        assert team_info.prompt == "Team prompt"


class TestSpawnMember:
    """Test spawn_member functionality"""

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_spawn_member_success(self, agent_team, sample_agent_card):
        """Test spawning a member successfully"""
        result = await agent_team.spawn_member(
            member_name="member1",
            display_name="Member One",
            agent_card=sample_agent_card,
            desc="Test member",
            prompt="Member prompt",
        )

        assert result.ok
        assert await agent_team.get_member("member1")

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_spawn_member_creates_in_database(self, agent_team, sample_agent_card, db):
        """Test that spawn_member creates member in database"""
        await agent_team.spawn_member(member_name="member1", display_name="Member One", agent_card=sample_agent_card)

        member = await db.member.get_member("member1", "test_team")
        assert member is not None
        assert member.member_name == "member1"
        assert member.display_name == "Member One"
        assert member.team_name == "test_team"
        assert member.status == MemberStatus.UNSTARTED.value
        assert member.execution_status == ExecutionStatus.IDLE.value

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_spawn_member_multiple(self, agent_team, sample_agent_card):
        """Test spawning multiple members"""
        await agent_team.spawn_member(member_name="member1", display_name="Member One", agent_card=sample_agent_card)
        await agent_team.spawn_member(member_name="member2", display_name="Member Two", agent_card=sample_agent_card)

        members = await agent_team.list_members()
        assert len(members) == 2

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_spawn_member_duplicate_returns_reason(self, agent_team, sample_agent_card):
        """Spawning a member that already exists should report the collision."""
        first = await agent_team.spawn_member(
            member_name="member1",
            display_name="Member One",
            agent_card=sample_agent_card,
        )
        assert first.ok

        second = await agent_team.spawn_member(
            member_name="member1",
            display_name="Duplicate",
            agent_card=sample_agent_card,
        )
        assert not second.ok
        assert "member1" in second.reason
        assert "already exists" in second.reason

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_spawn_member_with_minimal_args(self, agent_team, sample_agent_card):
        """Test spawning member with minimal arguments"""
        result = await agent_team.spawn_member(
            member_name="member1", display_name="Member One", agent_card=sample_agent_card
        )

        assert result.ok
        members = await agent_team.list_members()
        assert len(members) == 1
        assert "member1" == members[0].member_name


class TestApprovePlan:
    """Test approve_plan functionality"""

    @staticmethod
    async def _submit_member_plan(agent_team, member_name: str = "member1"):
        from openjiuwen.agent_teams.tools.task_manager import TeamTaskManager

        task = await agent_team.task_manager.add(title="Plan task", content="Do work")
        assert task.ok
        assign_result = await agent_team.task_manager.assign(task.task_id, member_name)
        assert assign_result.ok
        member_task_manager = TeamTaskManager(
            team_name=agent_team.team_name,
            member_name=member_name,
            db=agent_team.db,
            messager=agent_team.messager,
            plans_dir=agent_team.task_manager.plans_dir,
            team_plan_id=agent_team.task_manager.team_plan_id,
        )
        plan_path = agent_team.task_manager.plans_dir / "draft-plan.md"
        plan_path.parent.mkdir(parents=True, exist_ok=True)
        plan_path.write_text("1. inspect\n2. implement\n", encoding="utf-8")
        submit_result = await member_task_manager.submit_plan(
            task.task_id,
            plan_path=str(plan_path),
        )
        assert submit_result["success"] is True
        return task, submit_result["plan_id"]

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_approve_plan_success(self, agent_team, sample_agent_card):
        """Test approving a plan successfully"""
        # Create a member first
        await agent_team.spawn_member(
            member_name="member1",
            display_name="Member One",
            agent_card=sample_agent_card,
            mode=MemberMode.PLAN_MODE,
        )
        task, plan_id = await self._submit_member_plan(agent_team)

        # Approve plan
        result = await agent_team.approve_plan(plan_id=plan_id, approved=True, feedback="Plan looks good")

        assert result is True
        approved_task = await agent_team.task_manager.get(task.task_id)
        assert approved_task.status == TaskStatus.IN_PROGRESS.value

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_approve_plan_uses_task_event_without_duplicate_message(self, agent_team, sample_agent_card):
        """Test that approve_plan relies on task events instead of duplicate direct messages."""
        await agent_team.spawn_member(
            member_name="member1",
            display_name="Member One",
            agent_card=sample_agent_card,
            mode=MemberMode.PLAN_MODE,
        )
        _, plan_id = await self._submit_member_plan(agent_team)

        with patch.object(
            agent_team.message_manager, "send_message", new_callable=AsyncMock, return_value="msg123"
        ) as mock_send:
            result = await agent_team.approve_plan(plan_id=plan_id, approved=True, feedback="Great plan!")

            assert result is True
            mock_send.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_reject_plan_uses_task_event_without_duplicate_message(self, agent_team, sample_agent_card):
        """Test that rejecting a plan relies on task events instead of duplicate direct messages."""
        await agent_team.spawn_member(
            member_name="member1",
            display_name="Member One",
            agent_card=sample_agent_card,
            mode=MemberMode.PLAN_MODE,
        )
        task, plan_id = await self._submit_member_plan(agent_team)

        with patch.object(
            agent_team.message_manager, "send_message", new_callable=AsyncMock, return_value="msg123"
        ) as mock_send:
            result = await agent_team.approve_plan(plan_id=plan_id, approved=False, feedback="Please revise")

            assert result is True
            mock_send.assert_not_called()
            rejected_task = await agent_team.task_manager.get(task.task_id)
            assert rejected_task.status == TaskStatus.PLANNING.value

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_approve_plan_missing_plan(self, agent_team):
        """Test approving a non-existent plan."""
        result = await agent_team.approve_plan(plan_id="missing-plan", approved=True)

        assert result is False

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_approve_plan_without_feedback(self, agent_team, sample_agent_card):
        """Test approving plan without feedback"""
        await agent_team.spawn_member(
            member_name="member1",
            display_name="Member One",
            agent_card=sample_agent_card,
            mode=MemberMode.PLAN_MODE,
        )
        task, plan_id = await self._submit_member_plan(agent_team)

        with patch.object(
            agent_team.message_manager, "send_message", new_callable=AsyncMock, return_value="msg123"
        ) as mock_send:
            result = await agent_team.approve_plan(plan_id=plan_id, approved=True)

            assert result is True
            mock_send.assert_not_called()
            approved_task = await agent_team.task_manager.get(task.task_id)
            assert approved_task.status == TaskStatus.IN_PROGRESS.value


class TestApproveTool:
    """Test approve_tool functionality."""

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_approve_tool_success(self, agent_team, sample_agent_card):
        await agent_team.spawn_member(
            member_name="member1",
            display_name="Member One",
            agent_card=sample_agent_card,
        )

        result = await agent_team.approve_tool(
            member_name="member1",
            tool_call_id="call-1",
            approved=True,
            feedback="Looks safe",
            auto_confirm=True,
        )

        assert result is True
        agent_team.messager.publish.assert_awaited()
        published_message = agent_team.messager.publish.await_args.kwargs["message"]
        assert published_message.event_type == TeamEvent.TOOL_APPROVAL_RESULT
        assert published_message.payload["member_name"] == "member1"
        assert published_message.payload["tool_call_id"] == "call-1"
        assert published_message.payload["approved"] is True
        assert published_message.payload["auto_confirm"] is True

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_approve_tool_member_not_found(self, agent_team):
        result = await agent_team.approve_tool(
            member_name="missing",
            tool_call_id="call-1",
            approved=False,
        )

        assert result is False


class TestShutdownMember:
    """Test shutdown_member functionality"""

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_shutdown_member_success(self, agent_team, sample_agent_card, db):
        """Test shutting downser successfully"""
        await agent_team.spawn_member(
            member_name="member1", display_name="Member One", agent_card=sample_agent_card, status=MemberStatus.READY
        )

        result = await agent_team.shutdown_member(member_name="member1", force=False)

        assert result.ok

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_shutdown_member_updates_status(self, agent_team, sample_agent_card, db):
        """Test that shutdown_member updates member status"""
        await agent_team.spawn_member(
            member_name="member1", display_name="Member One", agent_card=sample_agent_card, status=MemberStatus.READY
        )

        await agent_team.shutdown_member(member_name="member1")

        member = await db.member.get_member("member1", "test_team")
        assert member.status == MemberStatus.SHUTDOWN_REQUESTED.value

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_shutdown_member_already_shutdown(self, agent_team, sample_agent_card, db):
        """Test shutting down an already shutdown member"""
        await agent_team.spawn_member(
            member_name="member1", display_name="Member One", agent_card=sample_agent_card, status=MemberStatus.READY
        )

        # First shutdown
        await agent_team.shutdown_member(member_name="member1")
        await db.member.update_member_status("member1", "team1", MemberStatus.SHUTDOWN.value)

        # Try to shutdown again
        result = await agent_team.shutdown_member(member_name="member1")
        assert result.ok

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_shutdown_member_not_found(self, agent_team):
        """Test shutting down non-existent member surfaces the reason."""
        result = await agent_team.shutdown_member(member_name="nonexistent_member")
        assert not result.ok
        assert "not found" in result.reason


class TestCancelMember:
    """Test cancel_member functionality"""

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_cancel_member_success(self, agent_team, sample_agent_card, db):
        """Test cancelling a member execution successfully"""
        await agent_team.spawn_member(member_name="member1", display_name="Member One", agent_card=sample_agent_card)

        result = await agent_team.cancel_member(member_name="member1")

        assert result is True

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_cancel_member_when_busy(self, agent_team, sample_agent_card, db):
        """Test cancelling a busy member"""
        await agent_team.spawn_member(member_name="member1", display_name="Member One", agent_card=sample_agent_card)
        # Set member to busy
        await db.member.update_member_status("member1", "team1", MemberStatus.BUSY.value)

        result = await agent_team.cancel_member(member_name="member1")
        assert result is True

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_cancel_member_when_not_busy(self, agent_team, sample_agent_card, db):
        """Test cancelling a non-busy member returns True (no-op)"""
        await agent_team.spawn_member(member_name="member1", display_name="Member One", agent_card=sample_agent_card)
        # Set member to ready (not busy)
        await db.member.update_member_status("member1", "team1", MemberStatus.READY.value)

        result = await agent_team.cancel_member(member_name="member1")
        assert result is True

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_cancel_member_not_found(self, agent_team):
        """Test cancelling non-existent member"""
        result = await agent_team.cancel_member(member_name="nonexistent_member")
        assert result is False

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_cancel_member_resets_claimed_tasks(self, agent_team, sample_agent_card, db, message_bus):
        """Test that cancelling a member resets their claimed tasks"""
        from openjiuwen.agent_teams.tools.task_manager import TeamTaskManager

        await agent_team.spawn_member(
            member_name="member1",
            display_name="Member One",
            agent_card=sample_agent_card,
            status=MemberStatus.BUSY,
            mode=MemberMode.BUILD_MODE,
        )

        # Create member1's task_manager
        member1_task_manager = TeamTaskManager(
            team_name="test_team", member_name="member1", db=db, messager=message_bus
        )

        # Create and claim tasks for the member using member1's task_manager
        task1 = await member1_task_manager.add(title="Task 1", content="Content 1")
        task2 = await member1_task_manager.add(title="Task 2", content="Content 2")
        task3 = await member1_task_manager.add(title="Task 3", content="Content 3")

        await member1_task_manager.claim(task1.task_id)
        await member1_task_manager.claim(task2.task_id)
        # task3 remains unclaimed

        # Verify tasks are claimed
        task1_claimed = await db.task.get_task(task1.task_id)
        task2_claimed = await db.task.get_task(task2.task_id)
        assert task1_claimed.status == TaskStatus.IN_PROGRESS.value
        assert task2_claimed.status == TaskStatus.IN_PROGRESS.value
        assert task1_claimed.assignee == "member1"
        assert task2_claimed.assignee == "member1"

        # Cancel member
        result = await agent_team.cancel_member(member_name="member1")
        assert result is True

        # Verify claimed tasks are reset to PENDING
        task1_reset = await db.task.get_task(task1.task_id)
        task2_reset = await db.task.get_task(task2.task_id)
        assert task1_reset.status == TaskStatus.PENDING.value
        assert task2_reset.status == TaskStatus.PENDING.value
        assert task1_reset.assignee is None
        assert task2_reset.assignee is None

        # Verify unclaimed task remains unchanged
        task3_unchanged = await db.task.get_task(task3.task_id)
        assert task3_unchanged.status == TaskStatus.PENDING.value
        assert task3_unchanged.assignee is None

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_cancel_member_no_claimed_tasks(self, agent_team, sample_agent_card, db):
        """Test cancelling a member with no claimed tasks"""
        await agent_team.spawn_member(
            member_name="member1", display_name="Member One", agent_card=sample_agent_card, status=MemberStatus.BUSY
        )

        # Create tasks but don't claim them
        task1 = await agent_team.task_manager.add(title="Task 1", content="Content 1")
        task2 = await agent_team.task_manager.add(title="Task 2", content="Content 2")

        # Cancel member
        result = await agent_team.cancel_member(member_name="member1")
        assert result is True

        # Verify tasks remain pending with no assignee
        task1_after = await db.task.get_task(task1.task_id)
        task2_after = await db.task.get_task(task2.task_id)
        assert task1_after.status == TaskStatus.PENDING.value
        assert task2_after.status == TaskStatus.PENDING.value
        assert task1_after.assignee is None
        assert task2_after.assignee is None


class TestCleanTeam:
    """Test clean_team functionality"""

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_clean_team_success(self, agent_team, sample_agent_card, db):
        """Test cleaning up a team successfully"""
        # Create members
        await agent_team.spawn_member(member_name="member1", display_name="Member One", agent_card=sample_agent_card)
        await agent_team.spawn_member(member_name="member2", display_name="Member Two", agent_card=sample_agent_card)

        # Shutdown all members
        await db.member.update_member_status("member1", "test_team", MemberStatus.SHUTDOWN_REQUESTED.value)
        await db.member.update_member_status("member1", "test_team", MemberStatus.SHUTDOWN.value)
        await db.member.update_member_status("member2", "test_team", MemberStatus.SHUTDOWN_REQUESTED.value)
        await db.member.update_member_status("member2", "test_team", MemberStatus.SHUTDOWN.value)

        result = await agent_team.clean_team()
        assert result is True

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_clean_team_blocks_when_organization_check_fails(self, agent_team, db):
        from unittest.mock import AsyncMock, MagicMock

        manager = MagicMock()
        manager.get_organization = AsyncMock(side_effect=RuntimeError("db down"))
        agent_team.org_task_manager = manager

        result = await agent_team.clean_team()

        assert result is False
        assert await db.team.team_exists(agent_team.team_name)

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_clean_team_fails_when_members_not_shutdown(self, agent_team, sample_agent_card, db):
        """Test that clean_team fails when members are not shutdown"""
        await agent_team.spawn_member(member_name="member1", display_name="Member One", agent_card=sample_agent_card)
        # Member is not shut down (status is BUSY)

        result = await agent_team.clean_team()
        assert result is False

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_clean_team_partial_shutdown(self, agent_team, sample_agent_card, db):
        """Test clean_team when only some members are shutdown"""
        await agent_team.spawn_member(member_name="member1", display_name="Member One", agent_card=sample_agent_card)
        await agent_team.spawn_member(member_name="member2", display_name="Member Two", agent_card=sample_agent_card)

        # Only shutdown one member
        await db.member.update_member_status("member1", "team1", MemberStatus.SHUTDOWN.value)

        result = await agent_team.clean_team()
        assert result is False


class TestGetMember:
    """Test get_member functionality"""

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_get_member_success(self, agent_team, sample_agent_card, db):
        """Test getting a member successfully"""
        await agent_team.spawn_member(
            member_name="member1", display_name="Member One", agent_card=sample_agent_card, desc="Test description"
        )

        member = await agent_team.get_member("member1")

        assert member is not None
        assert member.member_name == "member1"
        assert member.display_name == "Member One"
        assert member.team_name == "test_team"
        assert isinstance(member, TeamMember)

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_get_member_not_found(self, agent_team):
        """Test getting non-existent member"""
        member = await agent_team.get_member("nonexistent_member")
        assert member is None


class TestListMembers:
    """Test list_members functionality"""

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_list_members_empty(self, agent_team):
        """Test listing members when none exist"""
        members = await agent_team.list_members()
        assert members == []

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_list_members_with_members(self, agent_team, sample_agent_card):
        """Test listing members when they exist"""
        await agent_team.spawn_member(member_name="member1", display_name="Member One", agent_card=sample_agent_card)
        await agent_team.spawn_member(member_name="member2", display_name="Member Two", agent_card=sample_agent_card)

        members = await agent_team.list_members()

        assert len(members) == 2
        member_ids = [m.member_name for m in members]
        assert "member1" in member_ids
        assert "member2" in member_ids
        assert all(isinstance(m, TeamMember) for m in members)


class TestGetTeamInfo:
    """Test get_team_info functionality"""

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_get_team_info_success(self, agent_team):
        """Test getting team info successfully"""
        team_info = await agent_team.get_team_info()

        assert team_info is not None
        assert team_info.team_name == "test_team"
        assert team_info.display_name == "Test Team"
        assert team_info.leader_member_name == "leader1"
        assert isinstance(team_info, Team)

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_get_team_info_with_optional_fields(self, db, message_bus):
        """Test getting team info with optional fields"""
        await db.team.create_team(
            team_name="full_team",
            display_name="Full Team",
            leader_member_name="leader1",
            desc="Full description",
            prompt="Full prompt",
        )

        team = TeamBackend(team_name="full_team", member_name="leader1", db=db, messager=message_bus, is_leader=True)

        team_info = await team.get_team_info()

        assert team_info is not None
        assert team_info.team_name == "full_team"
        assert team_info.display_name == "Full Team"
        assert team_info.leader_member_name == "leader1"
        assert team_info.desc == "Full description"
        assert team_info.prompt == "Full prompt"
        assert team_info.created is not None

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_get_team_info_not_found(self, db, message_bus):
        """Test getting info for non-existent team"""
        team = TeamBackend(
            team_name="nonexistent_team", member_name="leader1", db=db, messager=message_bus, is_leader=True
        )

        team_info = await team.get_team_info()
        # Note: get_team_info uses db.get_team which returns None if not found
        assert team_info is None


class TestCancelTask:
    """Test cancel_task functionality"""

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_cancel_task_success(self, agent_team, db):
        """Test cancelling a task successfully"""
        # Create a task
        await db.task.create_task(
            task_id="task1", team_name="test_team", title="Test Task", content="Task content", status="pending"
        )

        result = await agent_team.cancel_task(task_id="task1")

        assert result is True
        # Verify task is cancelled
        task = await db.task.get_task("task1")
        assert task.status == "cancelled"

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_cancel_task_not_found(self, agent_team):
        """Test cancelling a non-existent task"""
        result = await agent_team.cancel_task(task_id="nonexistent_task")
        assert result is False

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_cancel_task_already_cancelled(self, agent_team, db):
        """Test cancelling an already cancelled task"""
        # Create and cancel a task
        await db.task.create_task(
            task_id="task1", team_name="test_team", title="Test Task", content="Task content", status="pending"
        )
        await db.task.update_task_status("task1", "cancelled")

        # Try to cancel again
        result = await agent_team.cancel_task(task_id="task1")
        assert result is True

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_cancel_task_with_assignee_sends_notification(self, agent_team, db):
        """Test cancelling a claimed task sends notification to assignee"""
        # Create a task and claim it
        await db.task.create_task(
            task_id="task1", team_name="test_team", title="Test Task", content="Task content", status="pending"
        )
        await db.task.claim_task(task_id="task1", member_name="member1")

        result = await agent_team.cancel_task(task_id="task1")

        assert result is True

        # Verify notification message was sent via database
        messages = await db.message.get_messages(team_name="test_team", to_member_name="member1")
        assert len(messages) == 1
        message = messages[0]
        assert "cancelled" in message.content.lower()
        assert "Test Task" in message.content
        assert message.from_member_name == "leader1"
        assert message.to_member_name == "member1"
        assert message.broadcast is False

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_cancel_task_without_assignee_no_notification(self, agent_team, db):
        """Test cancelling an unclaimed task doesn't send notification"""
        # Create an unclaimed task
        await db.task.create_task(
            task_id="task1", team_name="test_team", title="Test Task", content="Task content", status="pending"
        )

        result = await agent_team.cancel_task(task_id="task1")

        assert result is True

        # Verify no notification message was sent
        messages = await db.message.get_team_messages(team_name="test_team", broadcast=False)
        cancel_notifications = [m for m in messages if "cancelled" in m["content"].lower()]
        assert len(cancel_notifications) == 0


class TestCancelAllTasks:
    """Test cancel_all_tasks functionality"""

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_cancel_all_tasks_success(self, agent_team, db):
        """Test cancelling all tasks successfully"""
        # Create multiple tasks
        await db.task.create_task("task1", "test_team", "Task 1", "Content 1", "pending")
        await db.task.create_task("task2", "test_team", "Task 2", "Content 2", "pending")
        await db.task.create_task("task3", "test_team", "Task 3", "Content 3", "pending")

        # Cancel all tasks
        count = await agent_team.cancel_all_tasks()

        assert count == 3

        # Verify all tasks are cancelled
        task1 = await db.task.get_task("task1")
        task2 = await db.task.get_task("task2")
        task3 = await db.task.get_task("task3")
        assert task1.status == "cancelled"
        assert task2.status == "cancelled"
        assert task3.status == "cancelled"

        # Verify broadcast message was sent
        messages = await db.message.get_team_messages(team_name="test_team", broadcast=True)
        assert len(messages) == 1
        assert "All tasks (3) have been cancelled" in messages[0].content

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_cancel_all_tasks_mixed_status(self, agent_team, db):
        """Test cancelling tasks with mixed statuses"""
        # Create tasks with different statuses
        await db.task.create_task("task1", "test_team", "Task 1", "Content 1", "pending")
        await db.task.create_task("task2", "test_team", "Task 2", "Content 2", "in_progress")
        await db.task.claim_task("task2", "member1")
        await db.task.create_task("task3", "test_team", "Task 3", "Content 3", "cancelled")
        await db.task.create_task("task4", "test_team", "Task 4", "Content 4", "completed")

        # Cancel all tasks
        count = await agent_team.cancel_all_tasks()

        # Only pending and claimed tasks should be cancelled (2 tasks)
        assert count == 2

        # Verify
        task1 = await db.task.get_task("task1")
        task2 = await db.task.get_task("task2")
        task3 = await db.task.get_task("task3")
        task4 = await db.task.get_task("task4")
        assert task1.status == "cancelled"
        assert task2.status == "cancelled"
        assert task3.status == "cancelled"  # Stays cancelled
        assert task4.status == "completed"  # Stays completed

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_cancel_all_tasks_no_active_tasks(self, agent_team, db):
        """Test cancelling when no active tasks"""
        # Only have cancelled and completed tasks
        await db.task.create_task("task1", "test_team", "Task 1", "Content 1", "cancelled")
        await db.task.create_task("task2", "test_team", "Task 2", "Content 2", "completed")

        # Cancel all tasks
        count = await agent_team.cancel_all_tasks()

        assert count == 0

        # Verify no broadcast message was sent
        messages = await db.message.get_team_messages(team_name="test_team", broadcast=True)
        assert len(messages) == 0

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_cancel_all_tasks_empty_team(self, agent_team):
        """Test cancelling when team has no tasks"""
        count = await agent_team.cancel_all_tasks()
        assert count == 0


class TestTeamRuntimeContextDbConfig:
    """Test TeamRuntimeContext accepts DatabaseConfig."""

    @pytest.mark.level0
    def test_runtime_context_with_database_config(self):
        """Test TeamRuntimeContext accepts DatabaseConfig."""
        db_config = DatabaseConfig(
            db_type=DatabaseType.SQLITE,
            connection_string=":memory:",
        )
        context = TeamRuntimeContext(
            role=TeamRole.LEADER,
            member_name="leader1",
            team_spec=TeamSpec(team_name="test_team", display_name="Test Team"),
            db_config=db_config,
        )
        assert context.db_config.db_type == "sqlite"

    @pytest.mark.level0
    def test_runtime_context_default_database_config(self):
        """Test TeamRuntimeContext defaults to DatabaseConfig."""
        context = TeamRuntimeContext(
            role=TeamRole.LEADER,
            member_name="leader1",
            team_spec=TeamSpec(team_name="test_team", display_name="Test Team"),
        )
        assert isinstance(context.db_config, DatabaseConfig)
        assert context.db_config.db_type == DatabaseType.SQLITE


async def _seed_member(db: TeamDatabase, member_name: str, status: str) -> None:
    """Insert a team_member row for the 'test_team' fixture team."""
    await db.member.create_member(
        member_name=member_name,
        team_name="test_team",
        display_name=member_name,
        agent_card=AgentCard().model_dump_json(),
        status=status,
        mode=MemberMode.BUILD_MODE.value,
    )


async def _drain_one_task(agent_team: TeamBackend) -> None:
    """Add a single task and drive it to a terminal (completed) status."""
    task = await agent_team.task_manager.add(title="T", content="c")
    assert await agent_team.task_manager.claim(task.task_id)
    await agent_team.task_manager.complete(task.task_id)


@pytest.mark.asyncio
@pytest.mark.level0
async def test_is_team_completed_all_conditions_met(agent_team, db):
    """All members settled + all tasks terminal + no unread → snapshot returned."""
    await _seed_member(db, "leader1", MemberStatus.READY.value)
    await _seed_member(db, "member1", MemberStatus.READY.value)
    await _drain_one_task(agent_team)

    snapshot = await agent_team.is_team_completed()

    assert snapshot is not None
    assert snapshot.member_count == 2
    assert snapshot.task_count == 1


@pytest.mark.asyncio
@pytest.mark.level1
async def test_is_team_completed_member_busy_returns_none(agent_team, db):
    """A non-leader member still BUSY blocks completion."""
    await _seed_member(db, "leader1", MemberStatus.READY.value)
    await _seed_member(db, "member1", MemberStatus.BUSY.value)
    await _drain_one_task(agent_team)

    assert await agent_team.is_team_completed() is None


@pytest.mark.asyncio
@pytest.mark.level0
async def test_is_team_completed_member_error_returns_none(agent_team, db):
    """A preserved ERROR member blocks completion until recovery or shutdown."""
    await _seed_member(db, "leader1", MemberStatus.READY.value)
    await _seed_member(db, "member1", MemberStatus.ERROR.value)
    await _drain_one_task(agent_team)

    assert await agent_team.is_team_completed() is None


@pytest.mark.asyncio
@pytest.mark.level1
async def test_is_team_completed_leader_busy_returns_none(agent_team, db):
    """The leader counts as a member — a busy leader blocks completion."""
    await _seed_member(db, "leader1", MemberStatus.BUSY.value)
    await _seed_member(db, "member1", MemberStatus.READY.value)
    await _drain_one_task(agent_team)

    assert await agent_team.is_team_completed() is None


@pytest.mark.asyncio
@pytest.mark.level1
async def test_is_team_completed_pending_task_returns_none(agent_team, db):
    """A non-terminal task blocks completion."""
    await _seed_member(db, "leader1", MemberStatus.READY.value)
    await _seed_member(db, "member1", MemberStatus.READY.value)
    await agent_team.task_manager.add(title="T", content="c")

    assert await agent_team.is_team_completed() is None


@pytest.mark.asyncio
@pytest.mark.level1
async def test_is_team_completed_empty_task_list_returns_none(agent_team, db):
    """An empty task board is not a completed team."""
    await _seed_member(db, "leader1", MemberStatus.READY.value)
    await _seed_member(db, "member1", MemberStatus.READY.value)

    assert await agent_team.is_team_completed() is None


@pytest.mark.asyncio
@pytest.mark.level1
async def test_is_team_completed_unread_message_returns_none(agent_team, db):
    """An unread message blocks completion even when members and tasks are settled."""
    await _seed_member(db, "leader1", MemberStatus.READY.value)
    await _seed_member(db, "member1", MemberStatus.READY.value)
    await _drain_one_task(agent_team)
    await agent_team.message_manager.send_message(content="ping", to_member_name="member1")

    assert await agent_team.is_team_completed() is None


@pytest.mark.asyncio
@pytest.mark.level0
async def test_is_team_completed_ignores_unread_direct_to_non_member(agent_team, db):
    """A scheduled-dispatch temp reviewer has no member row and no mailbox; a row
    addressed to it can never be read and must not hold the team open."""
    await _seed_member(db, "leader1", MemberStatus.READY.value)
    await _seed_member(db, "member1", MemberStatus.READY.value)
    await _drain_one_task(agent_team)
    await agent_team.message_manager.send_message(content="", to_member_name="verifier_1")

    assert await agent_team.is_team_completed() is not None


@pytest.mark.asyncio
@pytest.mark.level1
async def test_is_team_completed_ignores_unread_direct_to_shutdown_member(agent_team, db):
    """Unread direct messages to SHUTDOWN members do not block completion."""
    await _seed_member(db, "leader1", MemberStatus.READY.value)
    await _seed_member(db, "member1", MemberStatus.SHUTDOWN.value)
    await _drain_one_task(agent_team)
    await agent_team.message_manager.send_message(content="shutdown notice", to_member_name="member1")

    snapshot = await agent_team.is_team_completed()

    assert snapshot is not None
    assert snapshot.member_count == 2
    assert snapshot.task_count == 1


@pytest.mark.asyncio
@pytest.mark.level1
async def test_is_team_completed_blocks_on_unread_broadcast(agent_team, db):
    """A pending broadcast blocks completion: any unread message gates conclusion."""
    await _seed_member(db, "leader1", MemberStatus.READY.value)
    await _seed_member(db, "member1", MemberStatus.READY.value)
    await _drain_one_task(agent_team)
    await agent_team.message_manager.broadcast_message(content="announce")

    assert await agent_team.is_team_completed() is None


@pytest.mark.asyncio
@pytest.mark.level0
async def test_clean_team_fires_callback_on_success(db, message_bus):
    """clean_team runs on_team_cleaned exactly once on the success path."""
    await db.team.create_team(
        team_name="cb_team",
        display_name="Callback Team",
        leader_member_name="leader1",
    )
    calls: list[int] = []

    async def _on_cleaned() -> None:
        calls.append(1)

    backend = TeamBackend(
        team_name="cb_team",
        member_name="leader1",
        db=db,
        messager=message_bus,
        is_leader=True,
        on_team_cleaned=_on_cleaned,
    )

    result = await backend.clean_team()

    assert result is True
    assert calls == [1]


@pytest.mark.asyncio
@pytest.mark.level0
async def test_build_team_fires_callback_on_success(db, message_bus):
    """build_team runs on_team_built exactly once on the success path."""
    calls: list[int] = []

    async def _on_built() -> None:
        calls.append(1)

    backend = TeamBackend(
        team_name="build_cb_team",
        member_name="leader1",
        db=db,
        messager=message_bus,
        is_leader=True,
        on_team_built=_on_built,
    )

    await backend.build_team(
        display_name="Build Callback Team",
        desc="Callback Team",
        leader_display_name="Leader",
        leader_desc="Leader persona",
    )

    assert calls == [1]


@pytest.mark.asyncio
@pytest.mark.level1
async def test_clean_team_skips_callback_on_failure(db, message_bus, sample_agent_card):
    """clean_team must NOT fire on_team_cleaned when members are still active."""
    await db.team.create_team(
        team_name="cb_fail_team",
        display_name="Callback Fail Team",
        leader_member_name="leader1",
    )
    calls: list[int] = []

    async def _on_cleaned() -> None:
        calls.append(1)

    backend = TeamBackend(
        team_name="cb_fail_team",
        member_name="leader1",
        db=db,
        messager=message_bus,
        is_leader=True,
        on_team_cleaned=_on_cleaned,
    )
    # Spawn a member left in a non-SHUTDOWN status so clean_team bails out.
    await backend.spawn_member(
        member_name="member1",
        display_name="Member One",
        agent_card=sample_agent_card,
    )

    result = await backend.clean_team()

    assert result is False
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.level1
async def test_clean_team_callback_failure_does_not_break_clean(db, message_bus):
    """A raising on_team_cleaned is swallowed; clean_team still succeeds."""
    await db.team.create_team(
        team_name="cb_raise_team",
        display_name="Callback Raise Team",
        leader_member_name="leader1",
    )

    async def _on_cleaned() -> None:
        raise RuntimeError("boom")

    backend = TeamBackend(
        team_name="cb_raise_team",
        member_name="leader1",
        db=db,
        messager=message_bus,
        is_leader=True,
        on_team_cleaned=_on_cleaned,
    )

    result = await backend.clean_team()

    assert result is True
    assert await backend.get_team_info() is None


@pytest.mark.asyncio
@pytest.mark.level1
async def test_clean_team_before_callback_failure_aborts_clean(db, message_bus):
    """A raising on_before_team_cleaned keeps DB rows so cleanup can be retried."""
    await db.team.create_team(
        team_name="cb_before_raise_team",
        display_name="Before Callback Raise Team",
        leader_member_name="leader1",
    )
    cleaned_calls: list[int] = []

    async def _on_before_cleaned() -> None:
        raise RuntimeError("boom")

    async def _on_cleaned() -> None:
        cleaned_calls.append(1)

    backend = TeamBackend(
        team_name="cb_before_raise_team",
        member_name="leader1",
        db=db,
        messager=message_bus,
        is_leader=True,
        on_before_team_cleaned=_on_before_cleaned,
        on_team_cleaned=_on_cleaned,
    )

    result = await backend.clean_team()

    assert result is False
    assert cleaned_calls == []
    assert await backend.get_team_info() is not None


@pytest.mark.asyncio
@pytest.mark.level1
async def test_clean_team_no_callback_is_noop(db, message_bus):
    """clean_team success path works when on_team_cleaned is not wired."""
    await db.team.create_team(
        team_name="no_cb_team",
        display_name="No Callback Team",
        leader_member_name="leader1",
    )
    backend = TeamBackend(
        team_name="no_cb_team",
        member_name="leader1",
        db=db,
        messager=message_bus,
        is_leader=True,
    )

    assert await backend.clean_team() is True


# ----------------------------------------------------------------------
# startup_member / startup / try_transition_member_status
# ----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.level0
async def test_startup_member_transitions_to_starting_then_spawns(db, message_bus):
    """startup_member atomically transitions UNSTARTED→STARTING and spawns."""
    team_id = "startup_team"
    await db.team.create_team(
        team_name=team_id,
        display_name="Startup Team",
        leader_member_name="leader1",
    )
    backend = TeamBackend(
        team_name=team_id,
        member_name="leader1",
        db=db,
        messager=message_bus,
        is_leader=True,
    )
    card = AgentCard(name="Dev1", description="dev 1", version="1.0.0")
    await backend.spawn_member(member_name="dev-1", display_name="Dev 1", agent_card=card)

    on_created = AsyncMock()
    result = await backend.startup_member("dev-1", on_created=on_created)

    assert result is True
    on_created.assert_awaited_once_with("dev-1")
    member = await db.member.get_member("dev-1", team_id)
    # STARTING state; agent process will later transition to READY.
    assert member.status == MemberStatus.STARTING.value


@pytest.mark.asyncio
@pytest.mark.level0
async def test_startup_member_returns_false_if_not_unstarted(db, message_bus):
    """startup_member skips members that are not UNSTARTED."""
    team_id = "skip_team"
    await db.team.create_team(
        team_name=team_id,
        display_name="Skip Team",
        leader_member_name="leader1",
    )
    backend = TeamBackend(
        team_name=team_id,
        member_name="leader1",
        db=db,
        messager=message_bus,
        is_leader=True,
    )
    card = AgentCard(name="Dev1", description="dev 1", version="1.0.0")
    await backend.spawn_member(member_name="dev-1", display_name="Dev 1", agent_card=card)
    # Manually transition to STARTING so startup_member sees non-UNSTARTED.
    await db.member.update_member_status("dev-1", team_id, MemberStatus.STARTING.value)

    on_created = AsyncMock()
    result = await backend.startup_member("dev-1", on_created=on_created)

    assert result is False
    on_created.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_startup_member_returns_false_for_unknown_member(db, message_bus):
    """startup_member returns False for a member that does not exist."""
    team_id = "unknown_team"
    await db.team.create_team(
        team_name=team_id,
        display_name="Unknown Team",
        leader_member_name="leader1",
    )
    backend = TeamBackend(
        team_name=team_id,
        member_name="leader1",
        db=db,
        messager=message_bus,
        is_leader=True,
    )

    on_created = AsyncMock()
    result = await backend.startup_member("ghost", on_created=on_created)

    assert result is False
    on_created.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_startup_member_rollback_on_spawn_failure(db, message_bus):
    """startup_member rolls back STARTING→UNSTARTED when on_created raises."""
    team_id = "rollback_team"
    await db.team.create_team(
        team_name=team_id,
        display_name="Rollback Team",
        leader_member_name="leader1",
    )
    backend = TeamBackend(
        team_name=team_id,
        member_name="leader1",
        db=db,
        messager=message_bus,
        is_leader=True,
    )
    card = AgentCard(name="Dev1", description="dev 1", version="1.0.0")
    await backend.spawn_member(member_name="dev-1", display_name="Dev 1", agent_card=card)

    on_created = AsyncMock(side_effect=RuntimeError("spawn crashed"))
    with pytest.raises(RuntimeError, match="spawn crashed"):
        await backend.startup_member("dev-1", on_created=on_created)

    # Status should be rolled back to UNSTARTED for retry.
    member = await db.member.get_member("dev-1", team_id)
    assert member.status == MemberStatus.UNSTARTED.value


@pytest.mark.asyncio
@pytest.mark.level0
async def test_startup_delegates_to_startup_member(db, message_bus):
    """startup() uses startup_member per member, so all go through STARTING CAS."""
    team_id = "batch_team"
    await db.team.create_team(
        team_name=team_id,
        display_name="Batch Team",
        leader_member_name="leader1",
    )
    backend = TeamBackend(
        team_name=team_id,
        member_name="leader1",
        db=db,
        messager=message_bus,
        is_leader=True,
    )
    card1 = AgentCard(name="Dev1", description="dev 1", version="1.0.0")
    card2 = AgentCard(name="Dev2", description="dev 2", version="1.0.0")
    await backend.spawn_member(member_name="dev-1", display_name="Dev 1", agent_card=card1)
    await backend.spawn_member(member_name="dev-2", display_name="Dev 2", agent_card=card2)

    on_created = AsyncMock()
    started = await backend.startup(on_created=on_created)

    assert sorted(started) == ["dev-1", "dev-2"]
    call_args = [call[0][0] for call in on_created.await_args_list]
    assert sorted(call_args) == ["dev-1", "dev-2"]
    # Both members should be in STARTING state.
    m1 = await db.member.get_member("dev-1", team_id)
    m2 = await db.member.get_member("dev-2", team_id)
    assert m1.status == MemberStatus.STARTING.value
    assert m2.status == MemberStatus.STARTING.value


@pytest.mark.asyncio
@pytest.mark.level0
async def test_try_transition_member_status_atomic_cas(db):
    """try_transition_member_status uses atomic UPDATE WHERE, only one caller succeeds."""
    team_id = "cas_team"
    await db.team.create_team(
        team_name=team_id,
        display_name="CAS Team",
        leader_member_name="leader1",
    )
    await db.member.create_member(
        member_name="dev-1",
        team_name=team_id,
        display_name="Dev 1",
        agent_card="{}",
        status=MemberStatus.UNSTARTED.value,
        role=TeamRole.TEAMMATE.value,
    )

    # First caller succeeds: UNSTARTED → STARTING.
    ok1 = await db.member.try_transition_member_status(
        "dev-1",
        team_id,
        MemberStatus.UNSTARTED,
        MemberStatus.STARTING,
    )
    assert ok1 is True

    # Second caller fails: member is now STARTING, not UNSTARTED.
    ok2 = await db.member.try_transition_member_status(
        "dev-1",
        team_id,
        MemberStatus.UNSTARTED,
        MemberStatus.STARTING,
    )
    assert ok2 is False


@pytest.mark.asyncio
@pytest.mark.level0
async def test_build_team_persists_leader_prompt(db, message_bus):
    """build_team writes the leader's private prompt onto the leader DB row.

    The leader's private prompt (LeaderSpec.prompt, supplied via ctx.prompt to
    the TeamBackend ``leader_prompt`` arg) must land on the leader member row —
    cold-recovery rebuilds the leader context from the DB, so a prompt that only
    lived in the runtime rail would be lost on recovery. The public leader_desc
    goes to desc; the private prompt goes to prompt.
    """
    backend = TeamBackend(
        team_name="lp_team",
        member_name="lead",
        db=db,
        messager=message_bus,
        is_leader=True,
        leader_prompt="private working agreement",
    )
    await backend.build_team(
        display_name="LP Team",
        desc="team goal",
        leader_display_name="Lead",
        leader_desc="public role blurb",
    )

    row = await db.member.get_member("lead", "lp_team")
    assert row is not None
    assert row.prompt == "private working agreement"
    assert row.desc == "public role blurb"


@pytest.mark.asyncio
@pytest.mark.level0
async def test_remove_cleanup_paths_unlinks_dir_link_without_touching_target(db, message_bus, tmp_path):
    """A registered directory link is unlinked only — never rmtree'd.

    Block C: ``shutil.rmtree`` on a Windows junction would descend and delete
    the target's shared contents. ``_remove_cleanup_paths`` must detect the
    link and remove only the link itself.
    """
    from openjiuwen.agent_teams.team_workspace.dir_links import (
        create_dir_link,
        is_dir_link,
    )

    backend = TeamBackend(
        team_name="clean_link_team",
        member_name="lead",
        db=db,
        messager=message_bus,
        is_leader=True,
    )
    target = tmp_path / "shared-asset"
    target.mkdir()
    (target / "keep.txt").write_text("keep", encoding="utf-8")
    link = tmp_path / "member_workspace"
    create_dir_link(target, link)
    assert is_dir_link(link)

    backend.register_cleanup_path(str(link))
    await backend._remove_cleanup_paths()

    assert not link.exists(), "link removed"
    assert (target / "keep.txt").exists(), "target contents preserved"


@pytest.mark.asyncio
@pytest.mark.level0
async def test_remove_cleanup_paths_rmtrees_plain_directory(db, message_bus, tmp_path):
    """A registered real directory is still rmtree'd."""
    backend = TeamBackend(
        team_name="clean_plain_team",
        member_name="lead",
        db=db,
        messager=message_bus,
        is_leader=True,
    )
    plain = tmp_path / "plain-dir"
    plain.mkdir()
    (plain / "x.txt").write_text("x", encoding="utf-8")
    backend.register_cleanup_path(str(plain))
    await backend._remove_cleanup_paths()
    assert not plain.exists()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_cleanup_member_workspace_links_releases_dynamic_real_dir(db, message_bus, tmp_path):
    """Team cleanup detaches member links and releases external real dirs.

    Block C P3: without this wiring, dynamic real dirs under ``.agent_teams/``
    accumulate across team cleanups — only the in-team link would be removed.
    """
    from openjiuwen.agent_teams import paths as apaths
    from openjiuwen.agent_teams.team_workspace.binder import (
        MEMBER_MODE_DYNAMIC,
        MemberWorkspaceBinder,
        TeamMemberBinding,
    )
    from openjiuwen.agent_teams.team_workspace.dir_links import is_dir_link
    from openjiuwen.agent_teams.team_workspace.paths import member_real_dir

    apaths.configure_openjiuwen_home(tmp_path / "oj-home")
    try:
        binder = MemberWorkspaceBinder()
        binder.setup(TeamMemberBinding(team_name="teamA", member_name="memX", mode=MEMBER_MODE_DYNAMIC))
        link = apaths.team_member_workspace_dir("teamA", "memX")
        real = member_real_dir("teamA", "memX", MEMBER_MODE_DYNAMIC)
        assert is_dir_link(link)
        assert real.is_dir()

        backend = TeamBackend(
            team_name="teamA",
            member_name="lead",
            db=db,
            messager=message_bus,
            is_leader=True,
        )
        backend._cleanup_member_workspace_links()

        assert not is_dir_link(link), "link detached"
        assert not real.exists(), "dynamic real dir released"
    finally:
        apaths.reset_openjiuwen_home()


# ----------------------------------------------------------------------
# autostart_unstarted — the shared auto-start funnel
# ----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.level0
async def test_autostart_unstarted_starts_every_unstarted_member(db, message_bus):
    """autostart_unstarted starts the whole UNSTARTED set via the injected callback."""
    team_id = "autostart_team"
    await db.team.create_team(
        team_name=team_id,
        display_name="Autostart Team",
        leader_member_name="leader1",
    )
    on_created = AsyncMock()
    backend = TeamBackend(
        team_name=team_id,
        member_name="leader1",
        db=db,
        messager=message_bus,
        is_leader=True,
        on_member_started=on_created,
    )
    card1 = AgentCard(name="Dev1", description="dev 1", version="1.0.0")
    card2 = AgentCard(name="Dev2", description="dev 2", version="1.0.0")
    await backend.spawn_member(member_name="dev-1", display_name="Dev 1", agent_card=card1)
    await backend.spawn_member(member_name="dev-2", display_name="Dev 2", agent_card=card2)

    started = await backend.autostart_unstarted()

    assert sorted(started) == ["dev-1", "dev-2"]
    assert sorted(call[0][0] for call in on_created.await_args_list) == ["dev-1", "dev-2"]


@pytest.mark.asyncio
@pytest.mark.level0
async def test_autostart_unstarted_is_idempotent(db, message_bus):
    """A second call finds nothing UNSTARTED and spawns nobody twice."""
    team_id = "autostart_idem_team"
    await db.team.create_team(
        team_name=team_id,
        display_name="Idem Team",
        leader_member_name="leader1",
    )
    on_created = AsyncMock()
    backend = TeamBackend(
        team_name=team_id,
        member_name="leader1",
        db=db,
        messager=message_bus,
        is_leader=True,
        on_member_started=on_created,
    )
    card = AgentCard(name="Dev1", description="dev 1", version="1.0.0")
    await backend.spawn_member(member_name="dev-1", display_name="Dev 1", agent_card=card)

    first = await backend.autostart_unstarted()
    second = await backend.autostart_unstarted()

    assert first == ["dev-1"]
    assert second == []
    on_created.assert_awaited_once_with("dev-1")


@pytest.mark.asyncio
@pytest.mark.level0
async def test_autostart_unstarted_noop_for_teammate(db, message_bus):
    """A non-leader backend owns no roster and starts nobody."""
    team_id = "autostart_teammate_team"
    await db.team.create_team(
        team_name=team_id,
        display_name="Teammate Team",
        leader_member_name="leader1",
    )
    leader = TeamBackend(
        team_name=team_id,
        member_name="leader1",
        db=db,
        messager=message_bus,
        is_leader=True,
    )
    card = AgentCard(name="Dev1", description="dev 1", version="1.0.0")
    await leader.spawn_member(member_name="dev-1", display_name="Dev 1", agent_card=card)

    on_created = AsyncMock()
    teammate = TeamBackend(
        team_name=team_id,
        member_name="dev-1",
        db=db,
        messager=message_bus,
        is_leader=False,
        on_member_started=on_created,
    )

    assert await teammate.autostart_unstarted() == []
    on_created.assert_not_awaited()


async def _task_scoped_backend(
    db: TeamDatabase,
    message_bus: Messager,
    team_id: str,
    on_created: AsyncMock,
) -> TeamBackend:
    """A leader backend holding UNSTARTED ``dev-1`` (resident) and ``tmp-1`` (lifetime=shutdown)."""
    await db.team.create_team(team_name=team_id, display_name=team_id, leader_member_name="leader1")
    backend = TeamBackend(
        team_name=team_id,
        member_name="leader1",
        db=db,
        messager=message_bus,
        is_leader=True,
        on_member_started=on_created,
    )
    card = AgentCard(name="Dev", description="dev", version="1.0.0")
    await backend.spawn_member(member_name="dev-1", display_name="Dev 1", agent_card=card)
    await backend.spawn_member(member_name="tmp-1", display_name="Tmp 1", agent_card=card, lifetime="shutdown")
    return backend


@pytest.mark.asyncio
@pytest.mark.level0
async def test_autostart_unstarted_skips_task_scoped_member_without_open_task(db, message_bus):
    """A task-scoped member whose only task was cancelled is not woken just to be retired."""
    from openjiuwen.agent_teams.schema.task import TaskGraphSpec

    on_created = AsyncMock()
    backend = await _task_scoped_backend(db, message_bus, "skip_scoped_team", on_created)
    graph = await backend.task_manager.add_graph([TaskGraphSpec(title="T", content="c", task_id="t1", assignee="tmp-1")])
    assert graph.ok
    await db.task.cancel_task("t1")

    started = await backend.autostart_unstarted()

    assert started == ["dev-1"]
    on_created.assert_awaited_once_with("dev-1")
    assert await backend.get_member_status("tmp-1") == MemberStatus.UNSTARTED.value


@pytest.mark.asyncio
@pytest.mark.level0
async def test_autostart_unstarted_for_a_broadcast_starts_idle_task_scoped_member(db, message_bus):
    """A broadcast is addressed to the idle task-scoped member too, so it is started to read it."""
    on_created = AsyncMock()
    backend = await _task_scoped_backend(db, message_bus, "broadcast_scoped_team", on_created)

    started = await backend.autostart_unstarted(include_idle_task_scoped=True)

    assert sorted(started) == ["dev-1", "tmp-1"]


@pytest.mark.asyncio
@pytest.mark.level0
async def test_autostart_unstarted_starts_task_scoped_member_with_open_task(db, message_bus):
    """A task-scoped member with work on the board starts like any other."""
    from openjiuwen.agent_teams.schema.task import TaskGraphSpec

    on_created = AsyncMock()
    backend = await _task_scoped_backend(db, message_bus, "start_scoped_team", on_created)
    graph = await backend.task_manager.add_graph([TaskGraphSpec(title="T", content="c", task_id="t1", assignee="tmp-1")])
    assert graph.ok

    started = await backend.autostart_unstarted()

    assert sorted(started) == ["dev-1", "tmp-1"]


@pytest.mark.asyncio
@pytest.mark.level0
async def test_wake_member_starts_unstarted_member_skipped_by_autostart(db, message_bus):
    """A message addressed by name still brings up the member the roster-wide start left alone."""
    on_created = AsyncMock()
    backend = await _task_scoped_backend(db, message_bus, "wake_scoped_team", on_created)
    assert await backend.autostart_unstarted() == ["dev-1"]

    assert await backend.wake_member("tmp-1") is True
    on_created.assert_awaited_with("tmp-1")


@pytest.mark.asyncio
@pytest.mark.level1
async def test_wake_member_recovers_without_spawn_callback(db, message_bus):
    """Recovering an ERROR member needs only the restart callback."""
    team_id = "wake_restart_only_team"
    await db.team.create_team(team_name=team_id, display_name=team_id, leader_member_name="leader1")
    on_restarted = AsyncMock(return_value=True)
    backend = TeamBackend(
        team_name=team_id,
        member_name="leader1",
        db=db,
        messager=message_bus,
        is_leader=True,
        on_member_restarted=on_restarted,
    )
    card = AgentCard(name="Dev", description="dev", version="1.0.0")
    await backend.spawn_member(member_name="dev-1", display_name="Dev 1", agent_card=card, status=MemberStatus.ERROR)

    assert await backend.wake_member("dev-1") is True
    on_restarted.assert_awaited_once_with("dev-1")


@pytest.mark.asyncio
@pytest.mark.level1
async def test_list_retired_members_returns_only_shutdown(db, message_bus):
    """Only SHUTDOWN counts as retired (DORMANT can still be woken), whatever the lifetime."""
    team_id = "retired_list_team"
    await db.team.create_team(team_name=team_id, display_name=team_id, leader_member_name="leader1")
    backend = TeamBackend(team_name=team_id, member_name="leader1", db=db, messager=message_bus, is_leader=True)
    card = AgentCard(name="Dev", description="dev", version="1.0.0")
    await backend.spawn_member(member_name="gone", display_name="Gone", agent_card=card, status=MemberStatus.SHUTDOWN)
    await backend.spawn_member(
        member_name="scoped",
        display_name="Scoped",
        agent_card=card,
        status=MemberStatus.SHUTDOWN,
        lifetime="shutdown",
    )
    await backend.spawn_member(member_name="napping", display_name="Nap", agent_card=card, status=MemberStatus.DORMANT)
    await backend.spawn_member(member_name="dev-1", display_name="Dev 1", agent_card=card)

    assert await backend.list_retired_members() == {"gone", "scoped"}


@pytest.mark.asyncio
@pytest.mark.level0
async def test_autostart_unstarted_noop_without_callback(db, message_bus):
    """No spawn callback means no process to launch — an external backend."""
    team_id = "autostart_nocb_team"
    await db.team.create_team(
        team_name=team_id,
        display_name="No Callback Team",
        leader_member_name="leader1",
    )
    backend = TeamBackend(
        team_name=team_id,
        member_name="leader1",
        db=db,
        messager=message_bus,
        is_leader=True,
    )
    card = AgentCard(name="Dev1", description="dev 1", version="1.0.0")
    await backend.spawn_member(member_name="dev-1", display_name="Dev 1", agent_card=card)

    assert await backend.autostart_unstarted() == []
    member = await db.member.get_member("dev-1", team_id)
    assert member.status == MemberStatus.UNSTARTED.value


@pytest.mark.asyncio
@pytest.mark.level0
async def test_recover_member_claims_error_before_restart(db, message_bus):
    """A direct recovery atomically changes ERROR to RESTARTING before spawn."""
    team_id = "recover_error_team"
    await db.team.create_team(
        team_name=team_id,
        display_name="Recover Error Team",
        leader_member_name="leader1",
    )
    on_restarted = AsyncMock(return_value=True)
    backend = TeamBackend(
        team_name=team_id,
        member_name="leader1",
        db=db,
        messager=message_bus,
        is_leader=True,
        on_member_restarted=on_restarted,
    )
    card = AgentCard(name="Dev1", description="dev 1", version="1.0.0")
    await backend.spawn_member(
        member_name="dev-1",
        display_name="Dev 1",
        agent_card=card,
        status=MemberStatus.ERROR,
    )

    assert await backend.recover_member("dev-1") is True
    on_restarted.assert_awaited_once_with("dev-1")
    member = await db.member.get_member("dev-1", team_id)
    assert member.status == MemberStatus.RESTARTING.value


@pytest.mark.asyncio
@pytest.mark.level1
async def test_recover_member_restores_error_when_restart_fails(db, message_bus):
    """A failed runtime replacement leaves the member visibly recoverable."""
    team_id = "recover_error_failure_team"
    await db.team.create_team(
        team_name=team_id,
        display_name="Recover Error Failure Team",
        leader_member_name="leader1",
    )
    backend = TeamBackend(
        team_name=team_id,
        member_name="leader1",
        db=db,
        messager=message_bus,
        is_leader=True,
        on_member_restarted=AsyncMock(return_value=False),
    )
    card = AgentCard(name="Dev1", description="dev 1", version="1.0.0")
    await backend.spawn_member(
        member_name="dev-1",
        display_name="Dev 1",
        agent_card=card,
        status=MemberStatus.ERROR,
    )

    assert await backend.recover_member("dev-1") is False
    member = await db.member.get_member("dev-1", team_id)
    assert member.status == MemberStatus.ERROR.value


@pytest.mark.asyncio
@pytest.mark.level0
async def test_shutdown_error_member_settles_without_runtime_event(db, message_bus):
    """An ERROR member reaches SHUTDOWN without waiting for a dead runtime."""
    team_id = "shutdown_error_team"
    await db.team.create_team(
        team_name=team_id,
        display_name="Shutdown Error Team",
        leader_member_name="leader1",
    )
    on_stopped = AsyncMock()
    backend = TeamBackend(
        team_name=team_id,
        member_name="leader1",
        db=db,
        messager=message_bus,
        is_leader=True,
        on_member_stopped=on_stopped,
    )
    card = AgentCard(name="Dev1", description="dev 1", version="1.0.0")
    await backend.spawn_member(
        member_name="dev-1",
        display_name="Dev 1",
        agent_card=card,
        status=MemberStatus.ERROR,
    )

    result = await backend.shutdown_member("dev-1")

    assert result.ok
    on_stopped.assert_awaited_once_with("dev-1")
    member = await db.member.get_member("dev-1", team_id)
    assert member.status == MemberStatus.SHUTDOWN.value
    assert await db.message.get_team_messages(team_name=team_id) == []


@pytest.mark.asyncio
@pytest.mark.level0
async def test_spawn_worktree_without_scope_rejects_before_registration(
    agent_team: TeamBackend,
    sample_agent_card: AgentCard,
    db: TeamDatabase,
) -> None:
    """Reject worktree isolation when no scope validator was configured."""
    result = await agent_team.spawn_member(
        member_name="isolated",
        display_name="Isolated",
        agent_card=sample_agent_card,
        isolation="worktree",
    )

    assert not result.ok
    assert "no worktree validator was configured" in result.reason
    assert await db.member.get_member("isolated", "test_team") is None


@pytest.mark.asyncio
@pytest.mark.level0
async def test_spawn_worktree_without_project_dir_rejects_before_registration(
    db: TeamDatabase,
    message_bus: Messager,
    sample_agent_card: AgentCard,
) -> None:
    """Expose the runtime's project-dir error before writing a member row."""
    spec = TeamAgentSpec(agents={}, build_context=SimpleNamespace(project_dir=None))

    async def validate_worktree(member_name: str) -> None:
        """Use the configured registration check."""
        await _validate_member_worktree_isolation(spec, "test_team", member_name)

    await db.team.create_team(
        team_name="test_team",
        display_name="Test Team",
        leader_member_name="leader1",
    )
    backend = TeamBackend(
        team_name="test_team",
        member_name="leader1",
        db=db,
        messager=message_bus,
        is_leader=True,
        validate_worktree_isolation=validate_worktree,
    )
    result = await backend.spawn_member(
        member_name="isolated",
        display_name="Isolated",
        agent_card=sample_agent_card,
        isolation="worktree",
    )

    assert not result.ok
    assert "build_context.project_dir" in result.reason
    assert await db.member.get_member("isolated", "test_team") is None


@pytest.mark.asyncio
@pytest.mark.level0
async def test_spawn_worktree_with_non_git_directory_rejects_before_registration(
    db: TeamDatabase,
    message_bus: Messager,
    sample_agent_card: AgentCard,
    tmp_path: Path,
) -> None:
    """Reject a regular directory without leaving a member record."""
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    spec = TeamAgentSpec(agents={}, build_context=SimpleNamespace(project_dir=str(project_dir)))

    async def validate_worktree(member_name: str) -> None:
        """Use the configured registration check."""
        await _validate_member_worktree_isolation(spec, "test_team", member_name)

    await db.team.create_team(
        team_name="test_team",
        display_name="Test Team",
        leader_member_name="leader1",
    )
    backend = TeamBackend(
        team_name="test_team",
        member_name="leader1",
        db=db,
        messager=message_bus,
        is_leader=True,
        validate_worktree_isolation=validate_worktree,
    )
    result = await backend.spawn_member(
        member_name="isolated",
        display_name="Isolated",
        agent_card=sample_agent_card,
        isolation="worktree",
    )

    assert not result.ok
    assert "not in a git repository" in result.reason
    assert await db.member.get_member("isolated", "test_team") is None


@pytest.mark.asyncio
@pytest.mark.level0
async def test_spawn_worktree_with_git_subdirectory_registers_member(
    db: TeamDatabase,
    message_bus: Messager,
    sample_agent_card: AgentCard,
    tmp_path: Path,
) -> None:
    """Accept worktree isolation when the runtime can resolve its scope."""
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    subprocess.run(
        ["git", "init", str(repo_dir)],
        check=True,
        capture_output=True,
        text=True,
    )
    project_dir = repo_dir / "source"
    project_dir.mkdir()
    spec = TeamAgentSpec(agents={}, build_context=SimpleNamespace(project_dir=str(project_dir)))

    async def validate_worktree(member_name: str) -> None:
        """Use the configured registration check."""
        await _validate_member_worktree_isolation(spec, "test_team", member_name)

    await db.team.create_team(
        team_name="test_team",
        display_name="Test Team",
        leader_member_name="leader1",
    )
    backend = TeamBackend(
        team_name="test_team",
        member_name="leader1",
        db=db,
        messager=message_bus,
        is_leader=True,
        validate_worktree_isolation=validate_worktree,
    )
    result = await backend.spawn_member(
        member_name="isolated",
        display_name="Isolated",
        agent_card=sample_agent_card,
        isolation="worktree",
    )

    assert result.ok
    assert await db.member.get_member("isolated", "test_team") is not None


# ---------------------------------------------------------------------------
# F_118: dormant members — wake, direct shutdown, fan-out immunity, completion
# ---------------------------------------------------------------------------


async def _dormant_backend(db, message_bus, team_id: str, **callbacks) -> TeamBackend:
    """A leader backend over a fresh team holding one DORMANT member ``dev-1``."""
    await db.team.create_team(team_name=team_id, display_name=team_id, leader_member_name="leader1")
    backend = TeamBackend(
        team_name=team_id,
        member_name="leader1",
        db=db,
        messager=message_bus,
        is_leader=True,
        **callbacks,
    )
    card = AgentCard(name="Dev1", description="dev 1", version="1.0.0")
    await backend.spawn_member(
        member_name="dev-1",
        display_name="Dev 1",
        agent_card=card,
        status=MemberStatus.DORMANT,
        lifetime="dormant",
    )
    return backend


@pytest.mark.asyncio
@pytest.mark.level0
async def test_recover_member_wakes_dormant_member(db, message_bus):
    """A single-recipient nudge claims DORMANT -> RESTARTING through the recovery CAS."""
    on_restarted = AsyncMock(return_value=True)
    backend = await _dormant_backend(db, message_bus, "wake_team", on_member_restarted=on_restarted)

    assert await backend.recover_member("dev-1") is True

    on_restarted.assert_awaited_once_with("dev-1")
    member = await db.member.get_member("dev-1", "wake_team")
    assert member.status == MemberStatus.RESTARTING.value


@pytest.mark.asyncio
@pytest.mark.level1
async def test_recover_member_failed_wake_returns_to_dormant(db, message_bus):
    """A wake whose restart fails rolls the row back to the state it was claimed from."""
    on_restarted = AsyncMock(return_value=False)
    backend = await _dormant_backend(db, message_bus, "wake_fail_team", on_member_restarted=on_restarted)

    assert await backend.recover_member("dev-1") is False

    member = await db.member.get_member("dev-1", "wake_fail_team")
    assert member.status == MemberStatus.DORMANT.value


@pytest.mark.asyncio
@pytest.mark.level1
async def test_recover_member_ignores_ready_member(db, message_bus):
    """Only ERROR / DORMANT rows are recoverable; a live member is never re-spawned by a nudge."""
    on_restarted = AsyncMock(return_value=True)
    backend = await _dormant_backend(db, message_bus, "wake_ready_team", on_member_restarted=on_restarted)
    await db.member.update_member_status("dev-1", "wake_ready_team", MemberStatus.RESTARTING.value)
    await db.member.update_member_status("dev-1", "wake_ready_team", MemberStatus.READY.value)

    assert await backend.recover_member("dev-1") is False
    on_restarted.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_shutdown_dormant_member_settles_directly(db, message_bus):
    """No runtime consumes a MEMBER_SHUTDOWN for a dormant member: land SHUTDOWN at once."""
    on_stopped = AsyncMock()
    backend = await _dormant_backend(db, message_bus, "shutdown_dormant_team", on_member_stopped=on_stopped)

    result = await backend.shutdown_member("dev-1")

    assert result.ok
    on_stopped.assert_awaited_once_with("dev-1")
    member = await db.member.get_member("dev-1", "shutdown_dormant_team")
    assert member.status == MemberStatus.SHUTDOWN.value
    # No shutdown notice row: nobody would read it.
    assert await db.message.get_team_messages(team_name="shutdown_dormant_team") == []


@pytest.mark.asyncio
@pytest.mark.level0
async def test_autostart_unstarted_leaves_dormant_members_asleep(db, message_bus):
    """Fan-out start touches UNSTARTED only; a dormant member wakes on explicit address alone."""
    on_created = AsyncMock()
    backend = await _dormant_backend(db, message_bus, "fanout_team", on_member_started=on_created)
    card = AgentCard(name="Dev2", description="dev 2", version="1.0.0")
    await backend.spawn_member(member_name="dev-2", display_name="Dev 2", agent_card=card)

    started = await backend.autostart_unstarted()

    assert started == ["dev-2"]
    member = await db.member.get_member("dev-1", "fanout_team")
    assert member.status == MemberStatus.DORMANT.value


@pytest.mark.asyncio
@pytest.mark.level0
async def test_is_team_completed_treats_dormant_as_settled_despite_unread(agent_team, db):
    """A dormant member is done; its unread broadcast is read on wake, not outstanding work."""
    await _seed_member(db, "leader1", MemberStatus.READY.value)
    await _seed_member(db, "member1", MemberStatus.DORMANT.value)
    await _drain_one_task(agent_team)
    await agent_team.message_manager.broadcast_message(content="announce")
    await agent_team.message_manager.send_message(content="later", to_member_name="member1")

    snapshot = await agent_team.is_team_completed()

    assert snapshot is not None
    assert snapshot.member_count == 2


@pytest.mark.asyncio
@pytest.mark.level0
async def test_retirement_projections(db, message_bus):
    """list_retirable_members / get_member_lifetime / members_with_unread / open counts feed the scan."""
    backend = await _dormant_backend(db, message_bus, "proj_team")
    card = AgentCard(name="X", description="x", version="1.0.0")
    await backend.spawn_member(member_name="dev-2", display_name="Dev 2", agent_card=card, lifetime="shutdown")
    await backend.spawn_member(member_name="dev-3", display_name="Dev 3", agent_card=card)
    await db.member.update_member_status("dev-2", "proj_team", MemberStatus.READY.value)
    await db.member.update_member_status("dev-3", "proj_team", MemberStatus.READY.value)
    await backend.spawn_member(member_name="dev-4", display_name="Dev 4", agent_card=card, lifetime="dormant")
    await db.member.update_member_status("dev-4", "proj_team", MemberStatus.READY.value)
    await db.member.update_member_status("dev-4", "proj_team", MemberStatus.BUSY.value)

    # dev-1 is DORMANT, dev-3 has no policy, dev-4 is mid-round: only idle dev-2 is a candidate.
    assert await backend.list_retirable_members() == [("dev-2", MemberStatus.READY.value, "shutdown")]
    assert await backend.get_member_lifetime("dev-1") == "dormant"
    assert await backend.get_member_lifetime("dev-3") is None
    assert await backend.get_member_lifetime("nobody") is None

    from openjiuwen.agent_teams.schema.task import TaskGraphSpec

    spec = TaskGraphSpec(title="T", content="c", task_id="t1", assignee="dev-2")
    graph = await backend.task_manager.add_graph([spec])
    assert graph.ok
    assert await backend.task_manager.open_task_counts_by_assignee() == {"dev-2": 1}
    await db.task.cancel_task("t1")
    assert await backend.task_manager.open_task_counts_by_assignee() == {}

    await backend.message_manager.send_message(content="hi", to_member_name="dev-2")
    assert await backend.message_manager.members_with_unread(["dev-2", "dev-3"]) == {"dev-2"}
    await backend.message_manager.broadcast_message(content="all")
    assert await backend.message_manager.members_with_unread(["dev-3"]) == {"dev-3"}


@pytest.mark.asyncio
@pytest.mark.level0
async def test_delete_unstarted_member_only_removes_untouched_rows(db, message_bus):
    """The rollback path deletes an UNSTARTED row and nothing else."""
    backend = await _dormant_backend(db, message_bus, "rollback_team")
    card = AgentCard(name="X", description="x", version="1.0.0")
    await backend.spawn_member(member_name="dev-2", display_name="Dev 2", agent_card=card, lifetime="shutdown")

    assert await backend.delete_unstarted_member("dev-2") is True
    assert await backend.member_exists("dev-2") is False
    # dev-1 is DORMANT, so it is not "untouched" and stays.
    assert await backend.delete_unstarted_member("dev-1") is False
    assert await backend.member_exists("dev-1") is True


@pytest.mark.asyncio
@pytest.mark.level0
async def test_shutdown_member_sends_no_notice_for_dormant_retirement(db, message_bus):
    """A dormant retirement writes the request and the event but no goodbye mail (it would only sit unread)."""
    await db.team.create_team(team_name="notice_team", display_name="n", leader_member_name="leader1")
    backend = TeamBackend(team_name="notice_team", member_name="leader1", db=db, messager=message_bus, is_leader=True)
    card = AgentCard(name="X", description="x", version="1.0.0")
    await backend.spawn_member(member_name="dormant-1", display_name="D", agent_card=card, lifetime="dormant")
    await backend.spawn_member(member_name="resident-1", display_name="R", agent_card=card)
    for name in ("dormant-1", "resident-1"):
        await db.member.update_member_status(name, "notice_team", MemberStatus.READY.value)

    assert (await backend.shutdown_member("dormant-1")).ok
    assert (await backend.shutdown_member("resident-1")).ok

    recipients = [m.to_member_name for m in await db.message.get_team_messages(team_name="notice_team")]
    assert recipients == ["resident-1"]
    for name in ("dormant-1", "resident-1"):
        assert (await db.member.get_member(name, "notice_team")).status == MemberStatus.SHUTDOWN_REQUESTED.value


def _shutdown_event_targets(message_bus) -> dict[str, str]:
    """``member_name -> target_status`` of every MEMBER_SHUTDOWN the bus saw."""
    targets = {}
    for call in message_bus.publish.await_args_list:
        message = call.kwargs["message"]
        if message.event_type == TeamEvent.MEMBER_SHUTDOWN:
            targets[message.payload["member_name"]] = message.payload["target_status"]
    return targets


@pytest.mark.asyncio
@pytest.mark.level0
async def test_shutdown_member_event_carries_retire_target(db, message_bus):
    """Observers learn from the event whether the member leaves the roster or goes dormant."""
    await db.team.create_team(team_name="target_team", display_name="t", leader_member_name="leader1")
    backend = TeamBackend(team_name="target_team", member_name="leader1", db=db, messager=message_bus, is_leader=True)
    card = AgentCard(name="X", description="x", version="1.0.0")
    await backend.spawn_member(member_name="dormant-1", display_name="D", agent_card=card, lifetime="dormant")
    await backend.spawn_member(member_name="dormant-2", display_name="D2", agent_card=card, lifetime="dormant")
    await backend.spawn_member(member_name="temp-1", display_name="T", agent_card=card, lifetime="shutdown")
    for name in ("dormant-1", "dormant-2", "temp-1"):
        await db.member.update_member_status(name, "target_team", MemberStatus.READY.value)

    assert (await backend.shutdown_member("dormant-1")).ok
    assert (await backend.shutdown_member("dormant-2", force=True)).ok
    assert (await backend.shutdown_member("temp-1")).ok

    assert _shutdown_event_targets(message_bus) == {
        "dormant-1": MemberStatus.DORMANT.value,
        "dormant-2": MemberStatus.SHUTDOWN.value,
        "temp-1": MemberStatus.SHUTDOWN.value,
    }


@pytest.mark.asyncio
@pytest.mark.level0
async def test_shutdown_dormant_member_event_targets_shutdown(db, message_bus):
    """Shutting down an already-dormant member removes it for good: the event says shut_down."""
    from openjiuwen.agent_teams.tools.tool_member import ShutdownMemberTool

    changed = AsyncMock()
    backend = await _dormant_backend(
        db, message_bus, "dormant_target_team", on_explicit_member_change=changed,
    )
    tool = ShutdownMemberTool(backend, lambda *_args, **_kwargs: "")

    assert (await tool.invoke({"member_name": "dev-1"})).success

    assert _shutdown_event_targets(message_bus) == {"dev-1": MemberStatus.SHUTDOWN.value}
    changed.assert_awaited_once_with("dev-1", {}, False)


@pytest.mark.asyncio
@pytest.mark.level0
async def test_delete_unstarted_member_releases_workspace(db, message_bus, monkeypatch):
    """Rolling back an inline member undoes spawn_member's workspace side effects too."""
    from openjiuwen.agent_teams.team_workspace import binder as binder_module

    await db.team.create_team(team_name="ws_team", display_name="w", leader_member_name="leader1")
    backend = TeamBackend(team_name="ws_team", member_name="leader1", db=db, messager=message_bus, is_leader=True)
    card = AgentCard(name="X", description="x", version="1.0.0")
    await backend.spawn_member(member_name="tmp-1", display_name="T", agent_card=card, lifetime="shutdown")

    calls: list[tuple[str, str]] = []
    primed: list[tuple[str, str, object]] = []

    class _FakeBinder:
        def release(self, team_name, member_name, **_kw):
            calls.append(("release", member_name))
            return True

        def delete_if_zero(self, team_name, member_name, **_kw):
            calls.append(("delete", member_name))
            return True

    monkeypatch.setattr(binder_module, "MemberWorkspaceBinder", _FakeBinder)
    backend._spec_evolution_enabled = True
    fake_cache = SimpleNamespace(fill_member_field=lambda m, f, c: primed.append((m, f, c)))
    monkeypatch.setattr(TeamBackend, "workspace_cache", property(lambda self: fake_cache))

    assert await backend.delete_unstarted_member("tmp-1") is True

    assert calls == [("release", "tmp-1"), ("delete", "tmp-1")]
    assert primed == [("tmp-1", "desc", None), ("tmp-1", "prompt", None)]
    assert not await backend.member_exists("tmp-1")


@pytest.mark.asyncio
@pytest.mark.level0
async def test_spawn_member_replaces_shutdown_member(db, message_bus):
    """A SHUTDOWN member's row is cleared so the same name can be re-created (issue #2504)."""
    await db.team.create_team(team_name="respawn_team", display_name="r", leader_member_name="leader1")
    backend = TeamBackend(team_name="respawn_team", member_name="leader1", db=db, messager=message_bus, is_leader=True)
    card = AgentCard(name="X", description="x", version="1.0.0")
    await backend.spawn_member(member_name="dev-1", display_name="Dev 1", agent_card=card)
    # Simulate a fully-settled shutdown (the two-phase flow lands here after round-end).
    await db.member.update_member_status("dev-1", "respawn_team", MemberStatus.SHUTDOWN.value)
    assert (await db.member.get_member("dev-1", "respawn_team")).status == MemberStatus.SHUTDOWN.value

    result = await backend.spawn_member(member_name="dev-1", display_name="Dev 1 reborn", agent_card=card)
    assert result.ok, f"re-spawn should succeed after shutdown, got: {result.reason}"
    member = await db.member.get_member("dev-1", "respawn_team")
    assert member is not None
    assert member.status == MemberStatus.UNSTARTED.value
    assert member.display_name == "Dev 1 reborn"


@pytest.mark.asyncio
@pytest.mark.level0
async def test_spawn_member_replaces_shutdown_requested_member(db, message_bus):
    """A SHUTDOWN_REQUESTED member is already departed and can be re-spawned (issue #2504).

    The two-phase shutdown may not have settled to SHUTDOWN yet (cross-process /
    round-end lag), but the member is already on its way out — spawn_member must
    not send the user away with "already exists" in that narrow window.
    """
    await db.team.create_team(team_name="sr_team", display_name="s", leader_member_name="leader1")
    backend = TeamBackend(team_name="sr_team", member_name="leader1", db=db, messager=message_bus, is_leader=True)
    card = AgentCard(name="X", description="x", version="1.0.0")
    await backend.spawn_member(member_name="dev-1", display_name="Dev 1", agent_card=card)
    # SHUTDOWN_REQUESTED is written by shutdown_member before the member settles
    # to SHUTDOWN; UNSTARTED->SHUTDOWN_REQUESTED is not a legal edge, so drive
    # the row there with a bare CAS (as the two-phase flow would after READY).
    assert await db.member.try_transition_member_status(
        "dev-1", "sr_team", MemberStatus.UNSTARTED, MemberStatus.SHUTDOWN_REQUESTED
    )

    result = await backend.spawn_member(member_name="dev-1", display_name="Dev 1 reborn", agent_card=card)
    assert result.ok, f"re-spawn should succeed after shutdown_requested, got: {result.reason}"
    member = await db.member.get_member("dev-1", "sr_team")
    assert member is not None
    assert member.status == MemberStatus.UNSTARTED.value


@pytest.mark.asyncio
@pytest.mark.level0
async def test_spawn_member_rejects_live_member_name(db, message_bus):
    """A non-departed member still blocks re-spawn under the same name."""
    await db.team.create_team(team_name="live_team", display_name="l", leader_member_name="leader1")
    backend = TeamBackend(team_name="live_team", member_name="leader1", db=db, messager=message_bus, is_leader=True)
    card = AgentCard(name="X", description="x", version="1.0.0")
    await backend.spawn_member(member_name="dev-1", display_name="Dev 1", agent_card=card)
    await db.member.update_member_status("dev-1", "live_team", MemberStatus.READY.value)

    result = await backend.spawn_member(member_name="dev-1", display_name="Dev 1 dup", agent_card=card)
    assert not result.ok
    assert "already exists" in result.reason


@pytest.mark.asyncio
@pytest.mark.level0
async def test_spawn_member_keeps_history_row_when_isolation_invalid(db, message_bus):
    """A bad isolation argument must not cost the departed history row.

    The delete runs only after all validations pass, so an invalid isolation
    leaves the SHUTDOWN row in place for the caller to retry.
    """
    await db.team.create_team(team_name="guard_team", display_name="g", leader_member_name="leader1")
    backend = TeamBackend(team_name="guard_team", member_name="leader1", db=db, messager=message_bus, is_leader=True)
    card = AgentCard(name="X", description="x", version="1.0.0")
    await backend.spawn_member(member_name="dev-1", display_name="Dev 1", agent_card=card)
    await db.member.update_member_status("dev-1", "guard_team", MemberStatus.SHUTDOWN.value)

    result = await backend.spawn_member(
        member_name="dev-1", display_name="Dev 1 dup", agent_card=card, isolation="jail"
    )
    assert not result.ok
    assert "isolation" in result.reason.lower()
    # The history row must still be there.
    member = await db.member.get_member("dev-1", "guard_team")
    assert member is not None
    assert member.status == MemberStatus.SHUTDOWN.value


@pytest.mark.asyncio
@pytest.mark.level0
async def test_delete_member_removes_departed_row(db, message_bus):
    """delete_member removes a departed row and rejects a live one (issue #2504)."""
    await db.team.create_team(team_name="del_team", display_name="d", leader_member_name="leader1")
    backend = TeamBackend(team_name="del_team", member_name="leader1", db=db, messager=message_bus, is_leader=True)
    card = AgentCard(name="X", description="x", version="1.0.0")
    await backend.spawn_member(member_name="dev-1", display_name="Dev 1", agent_card=card)
    await db.member.update_member_status("dev-1", "del_team", MemberStatus.SHUTDOWN.value)

    assert await backend.delete_member("dev-1") is True
    assert not await backend.member_exists("dev-1")
    assert await backend.delete_member("dev-1") is False


@pytest.mark.asyncio
@pytest.mark.level0
async def test_delete_member_rejects_live_row(db, message_bus):
    """delete_member refuses a non-departed member (DAO status guard)."""
    await db.team.create_team(team_name="live_del_team", display_name="ld", leader_member_name="leader1")
    backend = TeamBackend(team_name="live_del_team", member_name="leader1", db=db, messager=message_bus, is_leader=True)
    card = AgentCard(name="X", description="x", version="1.0.0")
    await backend.spawn_member(member_name="dev-1", display_name="Dev 1", agent_card=card)
    await db.member.update_member_status("dev-1", "live_del_team", MemberStatus.READY.value)

    assert await backend.delete_member("dev-1") is False
    assert await backend.member_exists("dev-1")


@pytest.mark.asyncio
@pytest.mark.level0
async def test_delete_member_releases_workspace(db, message_bus, monkeypatch):
    """delete_member releases the workspace / cache just like delete_unstarted_member."""
    from openjiuwen.agent_teams.team_workspace import binder as binder_module

    await db.team.create_team(team_name="ws_del_team", display_name="wd", leader_member_name="leader1")
    backend = TeamBackend(team_name="ws_del_team", member_name="leader1", db=db, messager=message_bus, is_leader=True)
    card = AgentCard(name="X", description="x", version="1.0.0")
    await backend.spawn_member(member_name="tmp-1", display_name="T", agent_card=card)
    await db.member.update_member_status("tmp-1", "ws_del_team", MemberStatus.SHUTDOWN.value)

    calls: list[tuple[str, str]] = []
    primed: list[tuple[str, str, object]] = []

    class _FakeBinder:
        def release(self, team_name, member_name, **_kw):
            calls.append(("release", member_name))
            return True

        def delete_if_zero(self, team_name, member_name, **_kw):
            calls.append(("delete", member_name))
            return True

    monkeypatch.setattr(binder_module, "MemberWorkspaceBinder", _FakeBinder)
    backend._spec_evolution_enabled = True
    fake_cache = SimpleNamespace(fill_member_field=lambda m, f, c: primed.append((m, f, c)))
    monkeypatch.setattr(TeamBackend, "workspace_cache", property(lambda self: fake_cache))

    assert await backend.delete_member("tmp-1") is True

    assert calls == [("release", "tmp-1"), ("delete", "tmp-1")]
    assert primed == [("tmp-1", "desc", None), ("tmp-1", "prompt", None)]
    assert not await backend.member_exists("tmp-1")


@pytest.mark.asyncio
@pytest.mark.level0
async def test_delete_member_resets_nonterminal_tasks(db, message_bus):
    """A departed member's in-flight tasks are reset after the row goes.

    Without this, re-spawning under the same name would silently attach the
    old member's in-flight tasks to the new member, who never claimed them and
    would be blocked from claiming new work by the one-active-task invariant.
    """
    from openjiuwen.agent_teams.schema.task import TaskGraphSpec

    await db.team.create_team(team_name="task_reset_team", display_name="tr", leader_member_name="leader1")
    backend = TeamBackend(team_name="task_reset_team", member_name="leader1", db=db, messager=message_bus, is_leader=True)
    card = AgentCard(name="X", description="x", version="1.0.0")
    await backend.spawn_member(member_name="dev-1", display_name="Dev 1", agent_card=card)
    # Assign an in-progress task to the member, then shut it down.
    graph = await backend.task_manager.add_graph(
        [TaskGraphSpec(title="T", content="c", task_id="t1", assignee="dev-1")]
    )
    assert graph.ok
    await db.task.update_task_status("t1", "in_progress")
    await db.member.update_member_status("dev-1", "task_reset_team", MemberStatus.SHUTDOWN.value)

    assert await backend.delete_member("dev-1") is True

    task = await backend.task_manager.get("t1")
    assert task is not None
    assert task.status == "pending"
    assert task.assignee is None


@pytest.mark.asyncio
@pytest.mark.level0
async def test_respawn_after_delete_does_not_inherit_stale_task(db, message_bus):
    """Re-spawned member does not silently inherit the old incarnation's task."""
    from openjiuwen.agent_teams.schema.task import TaskGraphSpec

    await db.team.create_team(team_name="inherit_team", display_name="i", leader_member_name="leader1")
    backend = TeamBackend(team_name="inherit_team", member_name="leader1", db=db, messager=message_bus, is_leader=True)
    card = AgentCard(name="X", description="x", version="1.0.0")
    await backend.spawn_member(member_name="dev-1", display_name="Dev 1", agent_card=card)
    graph = await backend.task_manager.add_graph(
        [TaskGraphSpec(title="T", content="c", task_id="t1", assignee="dev-1")]
    )
    assert graph.ok
    await db.task.update_task_status("t1", "in_progress")
    await db.member.update_member_status("dev-1", "inherit_team", MemberStatus.SHUTDOWN.value)

    result = await backend.spawn_member(member_name="dev-1", display_name="Dev 1 reborn", agent_card=card)
    assert result.ok, result.reason

    task = await backend.task_manager.get("t1")
    assert task is not None
    assert task.status == "pending"
    assert task.assignee is None
    # The re-spawned member is not blocked by the old task.
    assert await backend.task_manager.get_other_active_task_id("dev-1", "t1") is None


@pytest.mark.asyncio
@pytest.mark.level0
async def test_delete_member_skips_task_reset_when_delete_fails(db, message_bus):
    """Tasks are not reset when the departed-row delete does not apply.

    Guards the concurrent same-name respawn race (PR #4156 review): if the
    member row is not in a departed state (e.g. a concurrent respawn already
    created a new live row under the same name), ``delete_member`` must
    return ``False`` *without* touching that member's tasks — otherwise the
    new member's in-flight work would be silently reset.
    """
    from openjiuwen.agent_teams.schema.task import TaskGraphSpec

    await db.team.create_team(team_name="race_team", display_name="r", leader_member_name="leader1")
    backend = TeamBackend(team_name="race_team", member_name="leader1", db=db, messager=message_bus, is_leader=True)
    card = AgentCard(name="X", description="x", version="1.0.0")
    await backend.spawn_member(member_name="dev-1", display_name="Dev 1", agent_card=card)
    graph = await backend.task_manager.add_graph(
        [TaskGraphSpec(title="T", content="c", task_id="t1", assignee="dev-1")]
    )
    assert graph.ok
    await db.task.update_task_status("t1", "in_progress")

    # Member is READY (live, not departed) — the DAO status guard rejects
    # the delete. Tasks must stay exactly as they are.
    await db.member.update_member_status("dev-1", "race_team", MemberStatus.READY.value)

    assert await backend.delete_member("dev-1") is False

    task = await backend.task_manager.get("t1")
    assert task is not None
    assert task.status == "in_progress"
    assert task.assignee == "dev-1"
