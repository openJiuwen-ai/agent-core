# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for TeamTaskManager module"""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from openjiuwen.agent_teams.messager import Messager
from openjiuwen.agent_teams.schema.events import TeamEvent
from openjiuwen.agent_teams.schema.status import (
    MemberMode,
    MemberStatus,
    TaskStatus,
)
from openjiuwen.agent_teams.context import (
    reset_session_id,
    set_session_id,
)
from openjiuwen.agent_teams.tools.database import (
    DatabaseConfig,
    DatabaseType,
    TeamDatabase,
)
from openjiuwen.agent_teams.schema.task import TaskGraphSpec
from openjiuwen.agent_teams.tools import task_manager as task_manager_module
from openjiuwen.agent_teams.tools.task_manager import TeamTaskManager
from openjiuwen.core.single_agent import AgentCard
from openjiuwen.core.sys_operation.config import LocalWorkConfig


def test_plan_index_cleans_up_staged_file_when_publish_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed replacement leaves the readable index and no staging file."""
    index = tmp_path / "index.json"
    task_manager_module._json_write(index, {"plan_id": "existing"})

    def fail_replace(source: str, target: Path) -> None:
        assert target == index
        assert json.loads(Path(source).read_text(encoding="utf-8")) == {"plan_id": "new"}
        raise OSError("replacement failed")

    with monkeypatch.context() as scoped:
        scoped.setattr(task_manager_module.os, "replace", fail_replace)
        with pytest.raises(OSError, match="replacement failed"):
            task_manager_module._json_write(index, {"plan_id": "new"})

    assert list(tmp_path.iterdir()) == [index]
    assert json.loads(index.read_text(encoding="utf-8")) == {"plan_id": "existing"}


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


@pytest.fixture(autouse=True)
def _plan_workspace(tmp_path):
    """Expose the test temp dir as the agent workspace and cwd.

    ``submit_plan`` only accepts plan sources under the agent-visible roots;
    tests author their plan files in ``tmp_path``, so those roots point there
    for the duration of each test and the previous CwdState is restored.
    """
    from openjiuwen.core.sys_operation import cwd as cwd_module

    previous = cwd_module._cwd_state.get()
    cwd_module.init_cwd(str(tmp_path))
    try:
        yield
    finally:
        cwd_module._cwd_state.set(previous)


@pytest_asyncio.fixture
async def task_manager(db, message_bus):
    """Provide initialized task manager instance"""
    await db.team.create_team(
            team_name="test_team",
            display_name="Test Team",
            leader_member_name="leader1"
    )
    await db.member.create_member(
            member_name="member1",
            team_name="test_team",
            display_name="member1",
        agent_card=AgentCard().model_dump_json(),
        status=MemberStatus.BUSY.value,
        mode=MemberMode.BUILD_MODE.value
    )
    return TeamTaskManager(team_name="test_team", member_name="member1", db=db, messager=message_bus)


class TestTeamTaskManager:
    """Test team task manager operations"""

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_add_task_success(self, task_manager):
        """Test adding a task successfully"""
        task = await task_manager.add(
            title="Test Task",
            content="Test content"
        )
        assert task is not None
        assert task.title == "Test Task"
        assert task.content == "Test content"
        assert task.status == TaskStatus.PENDING.value
        assert task.team_name == "test_team"

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_add_task_with_dependencies(self, task_manager):
        """Test adding a task with dependencies"""
        # Create dependency tasks
        task1 = await task_manager.add(title="Task 1", content="Content 1")
        task2 = await task_manager.add(title="Task 2", content="Content 2")

        # Create task that depends on both
        task3 = await task_manager.add(
            title="Task 3",
            content="Content 3",
            dependencies=[task1.task_id, task2.task_id]
        )

        assert task3 is not None
        assert task3.status == TaskStatus.BLOCKED.value

        # Verify dependencies
        deps = await task_manager.get_dependencies(task3.task_id)
        assert len(deps) == 2
        dep_ids = [d.depends_on_task_id for d in deps]
        assert task1.task_id in dep_ids
        assert task2.task_id in dep_ids


class TestAddFailureReasons:
    """Verify that failed creates surface a reason instead of a bare None."""

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_add_duplicate_task_id_returns_reason(self, task_manager):
        """Reusing an existing task_id should report the collision."""
        first = await task_manager.add(
            title="Original",
            content="Content",
            task_id="dup-1",
        )
        assert first.ok

        second = await task_manager.add(
            title="Conflict",
            content="Content",
            task_id="dup-1",
        )
        assert not second.ok
        assert "dup-1" in second.reason

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_add_graph_circular_dep_returns_reason(self, task_manager):
        """Circular dependency rejection should surface a clear reason."""
        task_a = await task_manager.add(title="A", content="ca", task_id="a")
        assert task_a.ok

        # Create B depending on A — fine.
        task_b = await task_manager.add(title="B", content="cb", task_id="b", dependencies=["a"])
        assert task_b.ok

        # Now try to insert C such that A depends on C and C depends on B,
        # which would form A → C → B → A. The DB should reject it.
        result = await task_manager.add_graph(
            [TaskGraphSpec(title="C", content="cc", task_id="c", depends_on=("b",), depended_by=("a",))]
        )
        assert not result.ok
        assert result.reason


class TestClaimConflict:
    """Test claim conflict reporting."""

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_claim_by_second_member_reports_conflict_not_transition_error(self, db, message_bus):
        """A second member claiming a held task should fail with the real reason."""
        await db.team.create_team(
            team_name="conflict_team",
            display_name="Conflict Team",
            leader_member_name="leader",
        )
        for name in ("m1", "m2"):
            await db.member.create_member(
                member_name=name,
                team_name="conflict_team",
                display_name=name,
                agent_card=AgentCard().model_dump_json(),
                status="BUSY",
                mode=MemberMode.BUILD_MODE.value,
            )
        m1 = TeamTaskManager(
            team_name="conflict_team", member_name="m1", db=db, messager=message_bus,
        )
        m2 = TeamTaskManager(
            team_name="conflict_team", member_name="m2", db=db, messager=message_bus,
        )

        task = await m1.add(title="Shared Task", content="Work")
        first = await m1.claim(task.task_id)
        assert first.ok

        # Second member tries to claim; must report assignee conflict and fail
        # cleanly instead of raising an "invalid claimed → claimed" transition.
        second = await m2.claim(task.task_id)
        assert not second.ok
        assert "already claimed by m1" in second.reason

        task_state = await m1.get(task.task_id)
        assert task_state.status == TaskStatus.IN_PROGRESS.value
        assert task_state.assignee == "m1"


class TestTaskCompletionWithDependencyResolution:
    """Test task completion and dependency resolution"""

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_complete_task_is_idempotent(self, task_manager):
        """Completing the same task twice should succeed and not raise."""
        task = await task_manager.add(title="Idempotent Task", content="Content")
        assert await task_manager.claim(task.task_id)

        first = await task_manager.complete(task.task_id)
        assert first.ok

        second = await task_manager.complete(task.task_id)
        assert second.ok

        task_state = await task_manager.get(task.task_id)
        assert task_state.status == TaskStatus.COMPLETED.value

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_complete_task_after_reset_is_noop_race(self, task_manager):
        """A stale completion call after the task was reset must not error."""
        task = await task_manager.add(title="Racy Task", content="Content")
        assert await task_manager.claim(task.task_id)

        # Simulate recovery/pause: task is reset to pending while an old
        # completion coroutine is still in flight.
        reset = await task_manager.reset(task.task_id)
        assert reset.ok

        reset_state = await task_manager.get(task.task_id)
        assert reset_state.status == TaskStatus.PENDING.value
        assert reset_state.assignee is None

        # The old completion call should now be a safe no-op, not raise or log ERROR.
        result = await task_manager.complete(task.task_id)
        assert not result.ok

        # Task must stay pending and unassigned.
        final_state = await task_manager.get(task.task_id)
        assert final_state.status == TaskStatus.PENDING.value
        assert final_state.assignee is None

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_complete_task_sets_updated_at(self, task_manager):
        """Completing a task bumps updated_at so it reflects completion time."""
        task = await task_manager.add(title="Test Task", content="Content")
        assert await task_manager.claim(task.task_id)
        claimed = await task_manager.get(task.task_id)
        claimed_at = claimed.updated_at
        assert claimed_at is not None

        await task_manager.complete(task.task_id)

        task_updated = await task_manager.get(task.task_id)
        assert task_updated.updated_at is not None
        assert task_updated.updated_at >= claimed_at
        assert task_updated.status == TaskStatus.COMPLETED.value

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_complete_task_unblocks_dependent_tasks(self, task_manager):
        """Test that completing a task unblocks dependent tasks"""
        # Create tasks: task2 depends on task1, task3 depends on task1
        task1 = await task_manager.add(title="Task 1", content="Content 1")
        task2 = await task_manager.add(title="Task 2", content="Content 2", dependencies=[task1.task_id])
        task3 = await task_manager.add(title="Task 3", content="Content 3", dependencies=[task1.task_id])

        # claim task1
        assert await task_manager.claim(task1.task_id)

        # task2 and task3 should be BLOCKED
        task2_before = await task_manager.get(task2.task_id)
        task3_before = await task_manager.get(task3.task_id)
        assert task2.status == TaskStatus.BLOCKED.value
        assert task3_before.status == TaskStatus.BLOCKED.value

        # Complete task1
        await task_manager.complete(task1.task_id)

        # task2 and task3 should now be PENDING (unblocked)
        task2_after = await task_manager.get(task2.task_id)
        task3_after = await task_manager.get(task3.task_id)
        assert task2_after.status == TaskStatus.PENDING.value
        assert task3_after.status == TaskStatus.PENDING.value

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_complete_task_unblocks_under_concurrent_sessions(
        self, tmp_path, message_bus
    ):
        """File-backed regression: complete_task must still unblock dependents
        when a second coroutine is hammering the database in parallel.

        StaticPool used to hand the same DBAPI connection to every
        async session, so a sibling coroutine's COMMIT could land in
        the middle of complete_task's "resolve deps -> select dependents"
        sequence and silently roll back / mask the dependency update,
        leaving downstream tasks blocked. AsyncAdaptedQueuePool with
        size=1 prevents that by enforcing exclusive checkout.
        """
        token = set_session_id("concurrent_session")
        db_path = tmp_path / "team_concurrent.sqlite"
        database = TeamDatabase(
            DatabaseConfig(
                db_type=DatabaseType.SQLITE,
                connection_string=str(db_path),
            )
        )
        try:
            await database.initialize()
            await database.team.create_team(
                team_name="t",
                display_name="t",
                leader_member_name="leader",
            )
            await database.member.create_member(
                member_name="m1",
                team_name="t",
                display_name="m1",
                agent_card=AgentCard().model_dump_json(),
                status="BUSY",
                mode=MemberMode.BUILD_MODE.value,
            )
            tm = TeamTaskManager(
                team_name="t",
                member_name="m1",
                db=database,
                messager=message_bus,
            )

            # Build a chain count-1 -> count-2 -> ... -> count-5
            await tm.add(title="c1", content="", task_id="count-1")
            for i in range(2, 6):
                await tm.add(
                    title=f"c{i}",
                    content="",
                    task_id=f"count-{i}",
                    dependencies=[f"count-{i - 1}"],
                )

            assert await tm.claim("count-1")

            # While complete() runs, a second coroutine pounds the DB
            # with read+commit cycles to maximise the chance of session
            # interleaving on the shared connection.
            stop = asyncio.Event()

            async def hammer():
                while not stop.is_set():
                    await database.task.get_team_tasks("t")
                    await database.team.get_team("t")
                    await asyncio.sleep(0)

            hammer_task = asyncio.create_task(hammer())
            try:
                assert await tm.complete("count-1")
            finally:
                stop.set()
                await hammer_task

            count2 = await database.task.get_task("count-2")
            assert count2 is not None
            assert count2.status == TaskStatus.PENDING.value, (
                f"count-2 should be unblocked after count-1 completion, "
                f"got status={count2.status!r}"
            )

            unresolved = await database.task.get_unresolved_dependencies_count("count-2")
            assert unresolved == 0, (
                f"count-2 should have 0 unresolved deps, got {unresolved}"
            )
        finally:
            await database.close()
            reset_session_id(token)


# ---- add_graph: atomic batch graph creation --------------------------------


@pytest.mark.asyncio
@pytest.mark.level0
async def test_add_graph_forward_reference_within_batch(task_manager):
    """depends_on may reference tasks created later in the same batch."""
    result = await task_manager.add_graph(
        [
            TaskGraphSpec(title="Final", content="c", task_id="final", depends_on=("a1", "a2")),
            TaskGraphSpec(title="A1", content="c", task_id="a1"),
            TaskGraphSpec(title="A2", content="c", task_id="a2"),
        ]
    )
    assert result.ok, result.reason
    assert [t.task_id for t in result.tasks] == ["final", "a1", "a2"]

    statuses = {t.task_id: t.status for t in result.tasks}
    assert statuses["final"] == TaskStatus.BLOCKED.value
    assert statuses["a1"] == TaskStatus.PENDING.value
    assert statuses["a2"] == TaskStatus.PENDING.value

    deps = await task_manager.get_dependencies("final")
    assert sorted(d.depends_on_task_id for d in deps) == ["a1", "a2"]


@pytest.mark.asyncio
@pytest.mark.level0
async def test_add_graph_depended_by_wires_existing_tasks(task_manager):
    """depended_by inserts a new prerequisite before existing tasks."""
    task_a = await task_manager.add(title="A", content="c", task_id="a")
    task_c = await task_manager.add(title="C", content="c", task_id="c")
    assert task_a.ok and task_c.ok

    # Insert B between them: B depends on A, C now depends on B.
    result = await task_manager.add_graph(
        [TaskGraphSpec(title="B", content="c", task_id="b", depends_on=("a",), depended_by=("c",))]
    )
    assert result.ok, result.reason
    assert result.tasks[0].status == TaskStatus.BLOCKED.value

    c_updated = await task_manager.get("c")
    assert c_updated.status == TaskStatus.BLOCKED.value
    deps_c = await task_manager.get_dependencies("c")
    assert "b" in [d.depends_on_task_id for d in deps_c]


@pytest.mark.asyncio
@pytest.mark.level0
async def test_add_graph_atomic_rollback_on_bad_reference(task_manager):
    """One bad edge target rolls back the whole batch with the real reason."""
    result = await task_manager.add_graph(
        [
            TaskGraphSpec(title="Good", content="c", task_id="good"),
            TaskGraphSpec(title="Bad", content="c", task_id="bad", depends_on=("ghost",)),
        ]
    )
    assert not result.ok
    assert "ghost" in result.reason
    assert await task_manager.get("good") is None


@pytest.mark.asyncio
@pytest.mark.level1
async def test_add_graph_existing_id_collision_returns_reason(task_manager):
    """Colliding with a task already on the board reports the id."""
    first = await task_manager.add(title="First", content="c", task_id="dup")
    assert first.ok

    result = await task_manager.add_graph([TaskGraphSpec(title="Second", content="c", task_id="dup")])
    assert not result.ok
    assert "dup" in result.reason
    assert "already exists" in result.reason


@pytest.mark.asyncio
@pytest.mark.level1
async def test_add_graph_auto_generates_missing_task_ids(task_manager):
    """Specs without task_id get generated ids and land normally."""
    result = await task_manager.add_graph(
        [
            TaskGraphSpec(title="Auto 1", content="c"),
            TaskGraphSpec(title="Auto 2", content="c"),
        ]
    )
    assert result.ok, result.reason
    ids = [t.task_id for t in result.tasks]
    assert len(ids) == 2 and len(set(ids)) == 2
    for task_id in ids:
        assert await task_manager.get(task_id) is not None


@pytest.mark.asyncio
@pytest.mark.level1
async def test_add_graph_task_created_event_carries_assignee(task_manager, message_bus):
    """Created events state the assignee from creation time (B_20261116).

    Scheduled dispatch seeds every task PENDING with an assignee; the
    TaskCreatedEvent's member_name carries it so trajectory lane grouping can
    attribute a pending task to its owner before the scheduler starts it.
    Unassigned creations keep member_name unset.
    """
    result = await task_manager.add_graph(
        [
            TaskGraphSpec(title="Owned", content="c", task_id="t-owned", assignee="member1"),
            TaskGraphSpec(title="Pool", content="c", task_id="t-pool"),
        ]
    )
    assert result.ok, result.reason

    created_payloads = {
        call.kwargs["message"].payload["task_id"]: call.kwargs["message"].payload
        for call in message_bus.publish.call_args_list
        if getattr(call.kwargs.get("message"), "event_type", None) == TeamEvent.TASK_CREATED
    }
    assert created_payloads["t-owned"]["member_name"] == "member1"
    assert created_payloads["t-pool"].get("member_name") is None


@pytest.mark.asyncio
@pytest.mark.level1
async def test_add_graph_empty_specs(task_manager):
    """An empty batch is a no-op success."""
    result = await task_manager.add_graph([])
    assert result.ok
    assert result.tasks == []


class TestCancel:
    """Test cancel task functionality"""

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_cancel_pending_task(self, task_manager):
        """Test cancelling a pending task"""
        task = await task_manager.add(title="Task 1", content="Content 1")
        assert task.status == TaskStatus.PENDING.value

        result = await task_manager.cancel(task.task_id)
        assert result is not None
        assert result.status == TaskStatus.CANCELLED.value

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_cancel_claimed_task(self, task_manager):
        """Test cancelling a claimed task"""
        task = await task_manager.add(title="Task 1", content="Content 1")
        await task_manager.claim(task.task_id)
        assert task.status == TaskStatus.PENDING.value

        result = await task_manager.cancel(task.task_id)
        assert result is not None
        assert result.status == TaskStatus.CANCELLED.value

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_cancel_nonexistent_task(self, task_manager):
        """Test cancelling a non-existent task"""
        result = await task_manager.cancel("nonexistent-task-id")
        assert result is None

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_cancel_completed_task_fails(self, task_manager):
        """Test that cancelling a completed task fails (invalid state transition)"""
        task = await task_manager.add(title="Task 1", content="Content 1")
        await task_manager.claim(task.task_id)
        await task_manager.complete(task.task_id)

        # Cannot cancel a completed task
        result = await task_manager.cancel(task.task_id)
        assert result is None

        updated_task = await task_manager.get(task.task_id)
        assert updated_task.status == TaskStatus.COMPLETED.value

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_cancel_already_cancelled_task_is_idempotent(self, task_manager):
        """Cancelling a task that is already CANCELLED is a no-op rather
        than an error — the unified termination primitive treats the
        target state as the contract, so a second cancel returns the
        existing task unchanged."""
        task = await task_manager.add(title="Task 1", content="Content 1")
        await task_manager.cancel(task.task_id)

        result = await task_manager.cancel(task.task_id)
        assert result is not None
        assert result.task_id == task.task_id
        assert result.status == TaskStatus.CANCELLED.value

        updated_task = await task_manager.get(task.task_id)
        assert updated_task.status == TaskStatus.CANCELLED.value


class TestGetClaimableTasks:
    """Test get_claimable_tasks functionality"""

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_get_claimable_tasks_empty(self, task_manager):
        """Test getting claimable tasks when there are none"""
        claimable = await task_manager.get_claimable_tasks()
        assert claimable == []

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_get_claimable_tasks_pending(self, task_manager):
        """Test getting claimable tasks includes pending tasks"""
        task1 = await task_manager.add(title="Task 1", content="Content 1")
        task2 = await task_manager.add(title="Task 2", content="Content 2")

        claimable = await task_manager.get_claimable_tasks()
        assert len(claimable) == 2
        claimable_ids = [t.task_id for t in claimable]
        assert task1.task_id in claimable_ids
        assert task2.task_id in claimable_ids

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_get_claimable_tasks_excludes_blocked(self, task_manager):
        """Test that blocked tasks are not claimable"""
        task1 = await task_manager.add(title="Task 1", content="Content 1")
        task2 = await task_manager.add(title="Task 2", content="Content 2", dependencies=[task1.task_id])

        claimable = await task_manager.get_claimable_tasks()
        assert len(claimable) == 1
        assert claimable[0].task_id == task1.task_id

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_get_claimable_tasks_excludes_claimed(self, task_manager):
        """Test that claimed tasks are not claimable"""
        task1 = await task_manager.add(title="Task 1", content="Content 1")
        task2 = await task_manager.add(title="Task 2", content="Content 2")

        await task_manager.claim(task1.task_id)

        claimable = await task_manager.get_claimable_tasks()
        assert len(claimable) == 1
        assert claimable[0].task_id == task2.task_id

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_get_claimable_tasks_excludes_completed(self, task_manager):
        """Test that completed tasks are not claimable"""
        task1 = await task_manager.add(title="Task 1", content="Content 1")
        task2 = await task_manager.add(title="Task 2", content="Content 2")

        await task_manager.claim(task1.task_id)
        await task_manager.complete(task1.task_id)

        claimable = await task_manager.get_claimable_tasks()
        assert len(claimable) == 1
        assert claimable[0].task_id == task2.task_id

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_get_claimable_tasks_excludes_cancelled(self, task_manager):
        """Test that cancelled tasks are not claimable"""
        task1 = await task_manager.add(title="Task 1", content="Content 1")
        task2 = await task_manager.add(title="Task 2", content="Content 2")

        await task_manager.cancel(task1.task_id)

        claimable = await task_manager.get_claimable_tasks()
        assert len(claimable) == 1
        assert claimable[0].task_id == task2.task_id


class TestUpdateTask:
    """Test update_task functionality"""

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_update_task_title_only(self, task_manager):
        """Test updating task title only"""
        task = await task_manager.add(title="Original Title", content="Content")
        assert task.title == "Original Title"

        result = await task_manager.update_task(task.task_id, title="Updated Title")
        assert result.ok

        updated_task = await task_manager.get(task.task_id)
        assert updated_task.title == "Updated Title"
        assert updated_task.content == "Content"

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_update_task_content_only(self, task_manager):
        """Test updating task content only"""
        task = await task_manager.add(title="Title", content="Original Content")
        assert task.content == "Original Content"

        result = await task_manager.update_task(task.task_id, content="Updated Content")
        assert result.ok

        updated_task = await task_manager.get(task.task_id)
        assert updated_task.title == "Title"
        assert updated_task.content == "Updated Content"

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_update_task_both_title_and_content(self, task_manager):
        """Test updating both task title and content"""
        task = await task_manager.add(title="Original Title", content="Original Content")

        result = await task_manager.update_task(
            task.task_id,
            title="Updated Title",
            content="Updated Content"
        )
        assert result.ok

        updated_task = await task_manager.get(task.task_id)
        assert updated_task.title == "Updated Title"
        assert updated_task.content == "Updated Content"

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_update_task_not_found(self, task_manager):
        """Test updating non-existent task surfaces a reason."""
        result = await task_manager.update_task("nonexistent-task", title="New Title")
        assert not result.ok
        assert "not found" in result.reason

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_update_task_none_parameters(self, task_manager):
        """Test updating task with None parameters (no change)"""
        task = await task_manager.add(title="Title", content="Content")

        # Update with None values - should still succeed
        result = await task_manager.update_task(task.task_id, title=None, content=None)
        assert result.ok

        # Task should remain unchanged
        updated_task = await task_manager.get(task.task_id)
        assert updated_task.title == "Title"
        assert updated_task.content == "Content"


@pytest.mark.asyncio
@pytest.mark.level1
async def test_add_graph_batch_mixed_new_and_existing_deps(task_manager):
    """A batch may mix in-batch depends_on and edges to existing tasks."""
    existing = await task_manager.add(title="Existing", content="c", task_id="existing")
    assert existing.ok

    result = await task_manager.add_graph(
        [
            TaskGraphSpec(title="T1", content="c", task_id="t1", depends_on=("existing",)),
            TaskGraphSpec(title="T2", content="c", task_id="t2", depends_on=("t1",)),
            TaskGraphSpec(title="T3", content="c", task_id="t3"),
        ]
    )
    assert result.ok, result.reason
    statuses = {t.task_id: t.status for t in result.tasks}
    assert statuses["t1"] == TaskStatus.BLOCKED.value
    assert statuses["t2"] == TaskStatus.BLOCKED.value
    assert statuses["t3"] == TaskStatus.PENDING.value


@pytest.mark.asyncio
@pytest.mark.level1
async def test_add_graph_duplicate_ids_within_batch(task_manager):
    """Duplicate task_ids inside one batch fail atomically with a reason."""
    result = await task_manager.add_graph(
        [
            TaskGraphSpec(title="First", content="c", task_id="same"),
            TaskGraphSpec(title="Second", content="c", task_id="same"),
        ]
    )
    assert not result.ok
    assert "same" in result.reason
    assert await task_manager.get("same") is None


class TestCancelAllTasks:
    """Test cancel_all_tasks functionality"""

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_cancel_all_multiple_tasks(self, task_manager):
        """Test cancelling multiple tasks at once"""
        # Create multiple pending tasks
        task1 = await task_manager.add(title="Task 1", content="Content 1")
        task2 = await task_manager.add(title="Task 2", content="Content 2")
        task3 = await task_manager.add(title="Task 3", content="Content 3")

        # Cancel all tasks
        cancelled = await task_manager.cancel_all_tasks()

        assert len(cancelled) == 3

        # Verify all tasks are cancelled
        assert all(t.status == TaskStatus.CANCELLED.value for t in cancelled)

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_cancel_all_mixed_status(self, task_manager):
        """Test cancelling tasks with mixed statuses"""
        # Create tasks with different statuses
        task_pending = await task_manager.add(title="Pending", content="Content")
        task_claimed = await task_manager.add(title="Claimed", content="Content")
        await task_manager.claim(task_claimed.task_id)
        task_cancelled = await task_manager.add(title="Cancelled", content="Content")
        await task_manager.cancel(task_cancelled.task_id)
        task_completed = await task_manager.add(title="Completed", content="Content")
        await task_manager.claim(task_completed.task_id)
        await task_manager.complete(task_completed.task_id)

        # Cancel all - should only cancel non-cancelled, non-completed
        cancelled = await task_manager.cancel_all_tasks()

        # Should have cancelled pending, claimed tasks (and skipped cancelled, completed)
        assert len(cancelled) == 2

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_cancel_all_no_active_tasks(self, task_manager):
        """Test cancelling when no active tasks"""
        # Only have cancelled and completed tasks
        task_cancelled = await task_manager.add(title="Cancelled", content="Content")
        await task_manager.cancel(task_cancelled.task_id)
        task_completed = await task_manager.add(title="Completed", content="Content")
        await task_manager.claim(task_completed.task_id)
        await task_manager.complete(task_completed.task_id)

        # Cancel all
        cancelled = await task_manager.cancel_all_tasks()

        assert len(cancelled) == 0

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_cancel_all_empty_team(self, task_manager):
        """Test cancelling when team has no tasks"""
        cancelled = await task_manager.cancel_all_tasks()
        assert len(cancelled) == 0


class TestResetTask:
    """Test reset functionality"""

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_reset_claimed_task(self, task_manager):
        """Test resetting a claimed task back to pending"""
        task = await task_manager.add(title="Test Task", content="Content")
        await task_manager.claim(task.task_id)

        task_claimed = await task_manager.get(task.task_id)
        assert task_claimed.status == TaskStatus.IN_PROGRESS.value
        assert task_claimed.assignee == "member1"

        result = await task_manager.reset(task.task_id)
        assert result.ok

        task_reset = await task_manager.get(task.task_id)
        assert task_reset.status == TaskStatus.PENDING.value
        assert task_reset.assignee is None

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_reset_nonexistent_task(self, task_manager):
        """Test resetting a non-existent task"""
        result = await task_manager.reset("nonexistent-task-id")
        assert not result.ok
        assert "not found" in result.reason

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_reset_pending_task_fails(self, task_manager):
        """Test resetting a pending task fails with a clear reason."""
        task = await task_manager.add(title="Test Task", content="Content")
        assert task.status == TaskStatus.PENDING.value

        result = await task_manager.reset(task.task_id)
        assert not result.ok
        assert "pending" in result.reason

        task_after = await task_manager.get(task.task_id)
        assert task_after.status == TaskStatus.PENDING.value

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_reset_completed_task_fails(self, task_manager):
        """Test resetting a completed task fails with a clear reason."""
        task = await task_manager.add(title="Test Task", content="Content")
        await task_manager.claim(task.task_id)
        await task_manager.complete(task.task_id)

        result = await task_manager.reset(task.task_id)
        assert not result.ok
        assert "completed" in result.reason

        task_after = await task_manager.get(task.task_id)
        assert task_after.status == TaskStatus.COMPLETED.value

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_reset_cancelled_task_fails(self, task_manager):
        """Test resetting a cancelled task fails with a clear reason."""
        task = await task_manager.add(title="Test Task", content="Content")
        await task_manager.cancel(task.task_id)

        result = await task_manager.reset(task.task_id)
        assert not result.ok
        assert "cancelled" in result.reason

        task_after = await task_manager.get(task.task_id)
        assert task_after.status == TaskStatus.CANCELLED.value


class TestGetTasksByAssignee:
    """Test get_tasks_by_assignee functionality"""

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_get_tasks_by_assignee_empty(self, task_manager):
        """Test getting tasks by assignee when none exist"""
        tasks = await task_manager.get_tasks_by_assignee(member_name="member1")
        assert tasks == []

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_get_tasks_by_assignee_with_claimed_tasks(self, task_manager):
        """Test getting tasks assigned to a specific member"""
        task1 = await task_manager.add(title="Task 1", content="Content 1")
        await task_manager.claim(task1.task_id)

        task2 = await task_manager.add(title="Task 2", content="Content 2")
        await task_manager.claim(task2.task_id)

        tasks = await task_manager.get_tasks_by_assignee(member_name="member1")
        assert len(tasks) == 2
        task_ids = [t.task_id for t in tasks]
        assert task1.task_id in task_ids
        assert task2.task_id in task_ids

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_get_tasks_by_assignee_with_status_filter(self, task_manager):
        """Test getting tasks by assignee with status filter"""
        task1 = await task_manager.add(title="Task 1", content="Content 1")
        await task_manager.claim(task1.task_id)
        await task_manager.reset(task1.task_id)  # Reset back to pending

        task2 = await task_manager.add(title="Task 2", content="Content 2")
        await task_manager.claim(task2.task_id)

        # Get only in-progress tasks
        claimed_tasks = await task_manager.get_tasks_by_assignee(
            member_name="member1",
            status=TaskStatus.IN_PROGRESS.value
        )
        assert len(claimed_tasks) == 1
        assert claimed_tasks[0].task_id == task2.task_id

        await task_manager.complete(task2.task_id)
        # Get only completed tasks
        completed_tasks = await task_manager.get_tasks_by_assignee(
            member_name="member1",
            status=TaskStatus.COMPLETED.value
        )
        assert len(completed_tasks) == 1
        assert completed_tasks[0].task_id == task2.task_id

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_get_tasks_by_assignee_different_members(self, task_manager):
        """Test that tasks are correctly filtered by member"""
        task1 = await task_manager.add(title="Task 1", content="Content 1")
        await task_manager.claim(task1.task_id)

        tasks_member1 = await task_manager.get_tasks_by_assignee(member_name="member1")
        assert len(tasks_member1) == 1

        tasks_member2 = await task_manager.get_tasks_by_assignee(member_name="member2")
        assert len(tasks_member2) == 0


# ---------------------------------------------------------------------------
# Dependency-graph mutations through the manager layer.
#
# Plain pytest function style. Covers the manager-level guarantees on top
# of the database primitives: that a cycle bubbles up as TaskOpResult.fail
# with the diagnostic and that cancel propagates unblocking events.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.level0
async def test_add_dependencies_rejects_cycle(task_manager):
    """add_dependencies surfaces a cycle as a TaskOpResult failure.

    Regression guard: previously add_dependencies skipped cycle detection
    entirely and silently inserted a cycle-creating edge.
    """
    a = await task_manager.add(title="A", content="c")
    b = await task_manager.add(title="B", content="c", dependencies=[a.task_id])

    # b -> a already; trying to make a -> b would close A -> B -> A.
    result = await task_manager.add_dependencies(a.task_id, [b.task_id])
    assert result.ok is False
    assert "Circular dependency" in result.reason

    # a's dependency table stays empty — the rejected edge did not commit.
    deps_a = await task_manager.get_dependencies(a.task_id)
    assert deps_a == []


@pytest.mark.asyncio
@pytest.mark.level0
async def test_add_dependencies_refreshes_status(task_manager):
    """Adding an unresolved dep flips the task from PENDING to BLOCKED."""
    upstream = await task_manager.add(title="Up", content="c")
    downstream = await task_manager.add(title="Down", content="c")
    assert downstream.status == TaskStatus.PENDING.value

    result = await task_manager.add_dependencies(downstream.task_id, [upstream.task_id])
    assert result.ok is True

    refreshed = await task_manager.get(downstream.task_id)
    assert refreshed.status == TaskStatus.BLOCKED.value


@pytest.mark.asyncio
@pytest.mark.level0
async def test_cancel_unblocks_downstream_at_manager_layer(task_manager):
    """task_manager.cancel propagates downstream unblocking.

    The manager layer must surface the unblocked tasks as published
    TaskUnblockedEvent messages — this is what wakes the leader's
    coordinator loop.
    """
    upstream = await task_manager.add(title="Up", content="c")
    downstream = await task_manager.add(
        title="Down", content="c", dependencies=[upstream.task_id]
    )
    assert downstream.status == TaskStatus.BLOCKED.value

    result = await task_manager.cancel(upstream.task_id)
    assert result is not None
    assert result.status == TaskStatus.CANCELLED.value

    refreshed = await task_manager.get(downstream.task_id)
    assert refreshed.status == TaskStatus.PENDING.value


class TestAssign:
    """Test leader-driven task assignment."""

    @pytest.mark.asyncio
    @pytest.mark.level0
    async def test_assign_to_existing_member_succeeds(self, task_manager):
        """Happy path: assigning a pending task to a real member binds it."""
        task = await task_manager.add(title="T", content="c")

        result = await task_manager.assign(task.task_id, "member1")

        assert result.ok
        refreshed = await task_manager.get(task.task_id)
        assert refreshed.status == TaskStatus.IN_PROGRESS.value
        assert refreshed.assignee == "member1"

    @pytest.mark.asyncio
    @pytest.mark.level1
    async def test_assign_to_unknown_member_fails_at_manager_layer(self, task_manager):
        """Assignee must exist in team_member, otherwise the task would
        silently bind to a name no one serves (assignee has no DB FK)."""
        task = await task_manager.add(title="T", content="c")

        result = await task_manager.assign(task.task_id, "ghost")

        assert not result.ok
        assert "ghost" in result.reason
        refreshed = await task_manager.get(task.task_id)
        assert refreshed.status == TaskStatus.PENDING.value
        assert refreshed.assignee is None


def _published_events(message_bus, event_type: str) -> list:
    """Collect published EventMessage instances of a given event_type."""
    events = []
    for call in message_bus.publish.call_args_list:
        message = call.kwargs.get("message")
        if message is not None and message.event_type == event_type:
            events.append(message)
    return events


@pytest.mark.asyncio
@pytest.mark.level0
async def test_reset_emits_task_released(task_manager, message_bus):
    """Resetting a claimed task returns it to the claimable pool and
    publishes TASK_RELEASED so idle teammates learn it is claimable
    again."""
    task = await task_manager.add(title="T", content="c")
    assert await task_manager.claim(task.task_id)

    result = await task_manager.reset(task.task_id)
    assert result.ok

    released = _published_events(message_bus, TeamEvent.TASK_RELEASED)
    assert len(released) == 1
    assert released[0].payload["task_id"] == task.task_id


@pytest.mark.asyncio
@pytest.mark.level1
async def test_reset_failure_emits_no_task_released(task_manager, message_bus):
    """A failed reset (task not claimed) must not publish TASK_RELEASED."""
    task = await task_manager.add(title="T", content="c")

    result = await task_manager.reset(task.task_id)
    assert not result.ok

    assert _published_events(message_bus, TeamEvent.TASK_RELEASED) == []


@pytest.mark.asyncio
@pytest.mark.level0
async def test_complete_last_task_emits_task_list_drained(task_manager, message_bus):
    """Completing the only task drains the board and emits TASK_LIST_DRAINED."""
    task = await task_manager.add(title="T", content="c")
    assert await task_manager.claim(task.task_id)

    await task_manager.complete(task.task_id)

    drained = _published_events(message_bus, TeamEvent.TASK_LIST_DRAINED)
    assert len(drained) == 1
    assert drained[0].payload["task_count"] == 1
    assert drained[0].payload["team_name"] == "test_team"


@pytest.mark.asyncio
@pytest.mark.level1
async def test_complete_non_last_task_does_not_drain(task_manager, message_bus):
    """Completing one of several tasks leaves the board non-terminal."""
    task1 = await task_manager.add(title="T1", content="c")
    await task_manager.add(title="T2", content="c")
    assert await task_manager.claim(task1.task_id)

    await task_manager.complete(task1.task_id)

    assert _published_events(message_bus, TeamEvent.TASK_LIST_DRAINED) == []


@pytest.mark.asyncio
@pytest.mark.level1
async def test_cancel_last_task_emits_task_list_drained(task_manager, message_bus):
    """Cancelling the only task drains the board and emits TASK_LIST_DRAINED."""
    task = await task_manager.add(title="T", content="c")

    await task_manager.cancel(task.task_id)

    drained = _published_events(message_bus, TeamEvent.TASK_LIST_DRAINED)
    assert len(drained) == 1
    assert drained[0].payload["task_count"] == 1


@pytest.mark.asyncio
@pytest.mark.level1
async def test_cancel_all_tasks_emits_task_list_drained(task_manager, message_bus):
    """cancel_all_tasks drives every task terminal and drains the board once."""
    await task_manager.add(title="T1", content="c")
    await task_manager.add(title="T2", content="c")

    await task_manager.cancel_all_tasks()

    drained = _published_events(message_bus, TeamEvent.TASK_LIST_DRAINED)
    assert len(drained) == 1
    assert drained[0].payload["task_count"] == 2


@pytest.mark.asyncio
@pytest.mark.level1
async def test_empty_task_list_never_drains(task_manager, message_bus):
    """An empty board is not 'drained' — cancel_all_tasks on it emits nothing."""
    await task_manager.cancel_all_tasks()

    assert _published_events(message_bus, TeamEvent.TASK_LIST_DRAINED) == []


@pytest.mark.asyncio
@pytest.mark.level0
async def test_plan_mode_submit_approve_and_complete(db, message_bus, tmp_path):
    await db.team.create_team(
        team_name="plan_team",
        display_name="Plan Team",
        leader_member_name="leader",
    )
    await db.member.create_member(
        member_name="member1",
        team_name="plan_team",
        display_name="member1",
        agent_card=AgentCard().model_dump_json(),
        status="BUSY",
        mode=MemberMode.PLAN_MODE.value,
    )
    manager = TeamTaskManager(
        team_name="plan_team",
        member_name="member1",
        db=db,
        messager=message_bus,
        plans_dir=tmp_path / "plans",
        team_plan_id="plan_1",
    )

    task = await manager.add(title="Plan task", content="Do work")
    assert task.ok
    assert task.status == TaskStatus.PENDING.value

    claim_result = await manager.claim(task.task_id)
    assert not claim_result.ok
    assert "submit_plan" in claim_result.reason

    assign_result = await manager.assign(task.task_id, "member1")
    assert assign_result.ok
    approval_without_plan = await manager.approve_plan(
        plan_id="missing-plan",
        approved=True,
        feedback="too early",
        leader_name="leader",
    )
    assert not approval_without_plan.ok
    assert "not found" in approval_without_plan.reason

    before_missing_plan = await manager.get(task.task_id)
    missing_plan_result = await manager.submit_plan(
        task.task_id,
        plan_path=str(tmp_path / "missing_member_plan.md"),
        work_config=LocalWorkConfig(),
    )
    assert missing_plan_result["success"] is False
    after_missing_plan = await manager.get(task.task_id)
    assert after_missing_plan.status == before_missing_plan.status
    plan_index_path = tmp_path / "plans" / "index.json"
    if plan_index_path.exists():
        plan_index = json.loads(plan_index_path.read_text(encoding="utf-8"))
        assert task.task_id not in plan_index.get("tasks", {})

    draft_plan_path = tmp_path / "draft_member_plan.md"
    draft_plan_path.write_text("1. inspect\n2. implement\n", encoding="utf-8")
    submit_result = await manager.submit_plan(
        task.task_id,
        plan_path=str(draft_plan_path),
        work_config=LocalWorkConfig(),
    )
    assert submit_result["success"] is True
    assert submit_result["status"] == TaskStatus.PLANNING.value
    first_plan_id = submit_result["plan_id"]
    assert submit_result["leader_message_id"]
    leader_messages = await db.message.get_messages("plan_team", "leader")
    assert len(leader_messages) == 1
    assert leader_messages[0].from_member_name == "member1"
    assert f"Plan ID: {first_plan_id}" in leader_messages[0].content
    assert submit_result["member_plan_md"] in leader_messages[0].content
    assert Path(submit_result["member_plan_md"]).read_text(encoding="utf-8").startswith("1. inspect")
    assert Path(submit_result["member_plan_md"]).resolve() != draft_plan_path.resolve()

    claimed_task = await manager.get(task.task_id)
    assert claimed_task.status == TaskStatus.PLANNING.value
    assert claimed_task.assignee == "member1"

    before_approval = await manager.complete(task.task_id)
    assert not before_approval.ok

    rejection_result = await manager.approve_plan(
        plan_id=first_plan_id,
        approved=False,
        feedback="revise",
        leader_name="leader",
    )
    assert rejection_result.ok
    rejected_task = await manager.get(task.task_id)
    assert rejected_task.status == TaskStatus.PLANNING.value
    task_plan_dir = tmp_path / "plans" / "plan_1" / "tasks" / task.task_id
    assert not (task_plan_dir / "approval.json").exists()
    assert not (task_plan_dir / "manifest.json").exists()
    plan_index = json.loads((tmp_path / "plans" / "index.json").read_text(encoding="utf-8"))
    assert plan_index["tasks"][task.task_id]["decision"] == "reject"
    assert plan_index["tasks"][task.task_id]["latest_plan_id"] == first_plan_id
    assert plan_index["task_plans"][first_plan_id]["decision"] == "reject"

    still_before_approval = await manager.complete(task.task_id)
    assert not still_before_approval.ok

    stale_approval_result = await manager.approve_plan(
        plan_id=first_plan_id,
        approved=True,
        feedback="ok",
        leader_name="leader",
    )
    assert not stale_approval_result.ok
    assert "already reject" in stale_approval_result.reason

    revised_plan_path = tmp_path / "revised_member_plan.md"
    revised_plan_path.write_text("1. inspect deeper\n2. implement\n", encoding="utf-8")
    resubmit_result = await manager.submit_plan(
        task.task_id,
        plan_path=str(revised_plan_path),
        work_config=LocalWorkConfig(),
    )
    assert resubmit_result["success"] is True
    assert resubmit_result["status"] == TaskStatus.PLANNING.value
    second_plan_id = resubmit_result["plan_id"]
    assert second_plan_id != first_plan_id

    approval_result = await manager.approve_plan(
        plan_id=second_plan_id,
        approved=True,
        feedback="ok",
        leader_name="leader",
    )
    assert approval_result.ok
    plan_index = json.loads((tmp_path / "plans" / "index.json").read_text(encoding="utf-8"))
    assert plan_index["tasks"][task.task_id]["decision"] == "approve"
    assert plan_index["tasks"][task.task_id]["latest_plan_id"] == second_plan_id
    assert plan_index["task_plans"][second_plan_id]["decision"] == "approve"

    approved_task = await manager.get(task.task_id)
    assert approved_task.status == TaskStatus.IN_PROGRESS.value
    assert approved_task.assignee == "member1"

    complete_result = await manager.complete(task.task_id)
    assert complete_result.ok
    completed_task = await manager.get(task.task_id)
    assert completed_task.status == TaskStatus.COMPLETED.value

    index = json.loads((tmp_path / "plans" / "index.json").read_text(encoding="utf-8"))
    assert index["tasks"][task.task_id]["status"] == TaskStatus.COMPLETED.value


@pytest.mark.asyncio
@pytest.mark.level0
async def test_plan_mode_submit_plan_starts_preassigned_pending_task(db, message_bus, tmp_path):
    """A pre-assigned PENDING task can enter the plan gate via submit_plan."""
    await db.team.create_team(team_name="plan_team", display_name="Plan Team", leader_member_name="leader")
    await db.member.create_member(
        member_name="member1",
        team_name="plan_team",
        display_name="member1",
        agent_card=AgentCard().model_dump_json(),
        status="BUSY",
        mode=MemberMode.PLAN_MODE.value,
    )
    manager = TeamTaskManager(
        team_name="plan_team",
        member_name="member1",
        db=db,
        messager=message_bus,
        plans_dir=tmp_path / "plans",
        team_plan_id="plan_1",
    )
    created = await manager.add_graph(
        [TaskGraphSpec(title="Plan task", content="Do work", task_id="preassigned", assignee="member1")]
    )
    assert created.ok
    task = await manager.get("preassigned")
    assert task.status == TaskStatus.PENDING.value
    assert task.assignee == "member1"

    plan_path = tmp_path / "member_plan.md"
    plan_path.write_text("1. inspect\n2. implement\n", encoding="utf-8")
    result = await manager.submit_plan("preassigned", plan_path=str(plan_path), work_config=LocalWorkConfig())

    assert result["success"] is True
    assert result["status"] == TaskStatus.PLANNING.value
    updated = await manager.get("preassigned")
    assert updated.status == TaskStatus.PLANNING.value
    assert updated.assignee == "member1"


@pytest.mark.asyncio
@pytest.mark.level0
async def test_plan_mode_submit_plan_scheduled_waits_for_scheduler(db, message_bus, tmp_path):
    """Scheduled dispatch leaves a pre-assigned PENDING task to the scheduler."""
    await db.team.create_team(team_name="plan_team", display_name="Plan Team", leader_member_name="leader")
    await db.member.create_member(
        member_name="member1",
        team_name="plan_team",
        display_name="member1",
        agent_card=AgentCard().model_dump_json(),
        status="BUSY",
        mode=MemberMode.PLAN_MODE.value,
    )
    manager = TeamTaskManager(
        team_name="plan_team",
        member_name="member1",
        db=db,
        messager=message_bus,
        plans_dir=tmp_path / "plans",
        team_plan_id="plan_1",
        dispatch_mode="scheduled",
    )
    created = await manager.add_graph(
        [TaskGraphSpec(title="Plan task", content="Do work", task_id="preassigned", assignee="member1")]
    )
    assert created.ok
    plan_path = tmp_path / "member_plan.md"
    plan_path.write_text("1. inspect\n2. implement\n", encoding="utf-8")

    result = await manager.submit_plan("preassigned", plan_path=str(plan_path), work_config=LocalWorkConfig())

    assert result["success"] is True
    assert result["status"] == TaskStatus.PENDING.value
    assert result["pending_dispatch"] is True
    updated = await manager.get("preassigned")
    assert updated.status == TaskStatus.PENDING.value
    assert updated.assignee == "member1"
    assert _published_events(message_bus, TeamEvent.TASK_PLAN_REQUEST) == []
    assert _published_events(message_bus, TeamEvent.TASK_STARTED) == []


@pytest.mark.asyncio
@pytest.mark.level0
async def test_plan_mode_submit_plan_scheduled_rejects_unassigned_task(db, message_bus, tmp_path):
    """Scheduled members must not self-claim an unassigned task via submit_plan."""
    await db.team.create_team(team_name="plan_team", display_name="Plan Team", leader_member_name="leader")
    await db.member.create_member(
        member_name="member1",
        team_name="plan_team",
        display_name="member1",
        agent_card=AgentCard().model_dump_json(),
        status="BUSY",
        mode=MemberMode.PLAN_MODE.value,
    )
    manager = TeamTaskManager(
        team_name="plan_team",
        member_name="member1",
        db=db,
        messager=message_bus,
        plans_dir=tmp_path / "plans",
        team_plan_id="plan_1",
        dispatch_mode="scheduled",
    )
    task = await manager.add(title="Plan task", content="Do work")
    assert task.ok
    assert task.assignee is None
    plan_path = tmp_path / "member_plan.md"
    plan_path.write_text("1. inspect\n2. implement\n", encoding="utf-8")

    result = await manager.submit_plan(task.task_id, plan_path=str(plan_path), work_config=LocalWorkConfig())

    assert result["success"] is False
    assert result["status"] == TaskStatus.PENDING.value
    assert "has no assignee" in result["message"]
    updated = await manager.get(task.task_id)
    assert updated.status == TaskStatus.PENDING.value
    assert updated.assignee is None
    assert _published_events(message_bus, TeamEvent.TASK_PLAN_REQUEST) == []
    assert _published_events(message_bus, TeamEvent.TASK_STARTED) == []


@pytest.mark.asyncio
@pytest.mark.level0
async def test_plan_mode_submit_plan_scheduled_after_start_records_plan_once(db, message_bus, tmp_path):
    """After the scheduler starts the task, the same plan_id is recorded once."""
    await db.team.create_team(team_name="plan_team", display_name="Plan Team", leader_member_name="leader")
    await db.member.create_member(
        member_name="member1",
        team_name="plan_team",
        display_name="member1",
        agent_card=AgentCard().model_dump_json(),
        status="BUSY",
        mode=MemberMode.PLAN_MODE.value,
    )
    manager = TeamTaskManager(
        team_name="plan_team",
        member_name="member1",
        db=db,
        messager=message_bus,
        plans_dir=tmp_path / "plans",
        team_plan_id="plan_1",
        dispatch_mode="scheduled",
    )
    created = await manager.add_graph(
        [TaskGraphSpec(title="Plan task", content="Do work", task_id="preassigned", assignee="member1")]
    )
    assert created.ok
    plan_path = tmp_path / "member_plan.md"
    plan_path.write_text("1. inspect\n2. implement\n", encoding="utf-8")

    first = await manager.submit_plan("preassigned", plan_path=str(plan_path), plan_id="plan-a", work_config=LocalWorkConfig())
    assert first["success"] is True
    assert first["status"] == TaskStatus.PENDING.value
    assert first["pending_dispatch"] is True
    assert _published_events(message_bus, TeamEvent.TASK_PLAN_REQUEST) == []
    assert not (tmp_path / "plans" / "index.json").exists()

    started = await manager.start_task("preassigned")
    assert started.ok
    updated = await manager.get("preassigned")
    assert updated.status == TaskStatus.PLANNING.value
    assert len(_published_events(message_bus, TeamEvent.TASK_STARTED)) == 1

    second = await manager.submit_plan("preassigned", plan_path=str(plan_path), plan_id="plan-a", work_config=LocalWorkConfig())
    assert second["success"] is True
    assert second["status"] == TaskStatus.PLANNING.value
    assert second["plan_id"] == "plan-a"

    plan_index = json.loads((tmp_path / "plans" / "index.json").read_text(encoding="utf-8"))
    assert plan_index["task_plans"]["plan-a"]["decision"] == "pending"
    assert plan_index["tasks"]["preassigned"]["latest_plan_id"] == "plan-a"
    assert len(_published_events(message_bus, TeamEvent.TASK_PLAN_REQUEST)) == 1
    leader_messages = await db.message.get_messages("plan_team", "leader")
    assert len(leader_messages) == 1
    assert "plan-a" in leader_messages[0].content


@pytest.mark.asyncio
@pytest.mark.level0
async def test_plan_mode_submit_plan_rejects_in_progress_task(db, message_bus, tmp_path):
    """A plan cannot be submitted after approval; the plan gate is closed."""
    await db.team.create_team(team_name="plan_team", display_name="Plan Team", leader_member_name="leader")
    await db.member.create_member(
        member_name="member1",
        team_name="plan_team",
        display_name="member1",
        agent_card=AgentCard().model_dump_json(),
        status="BUSY",
        mode=MemberMode.PLAN_MODE.value,
    )
    manager = TeamTaskManager(
        team_name="plan_team",
        member_name="member1",
        db=db,
        messager=message_bus,
        plans_dir=tmp_path / "plans",
        team_plan_id="plan_1",
    )
    task = await manager.add(title="Plan task", content="Do work")
    assert task.ok
    plan_path = tmp_path / "member_plan.md"
    plan_path.write_text("1. inspect\n2. implement\n", encoding="utf-8")

    submitted = await manager.submit_plan(task.task_id, plan_path=str(plan_path), plan_id="plan-a", work_config=LocalWorkConfig())
    assert submitted["success"] is True
    approved = await manager.approve_plan(plan_id="plan-a", approved=True, leader_name="leader")
    assert approved.ok
    in_progress = await manager.get(task.task_id)
    assert in_progress.status == TaskStatus.IN_PROGRESS.value

    revised_plan_path = tmp_path / "revised_member_plan.md"
    revised_plan_path.write_text("1. inspect deeper\n2. implement\n", encoding="utf-8")
    resubmitted = await manager.submit_plan(
        task.task_id,
        plan_path=str(revised_plan_path),
        plan_id="plan-b",
        work_config=LocalWorkConfig(),
    )

    assert resubmitted["success"] is False
    assert resubmitted["status"] == TaskStatus.IN_PROGRESS.value
    assert "already in progress" in resubmitted["message"]
    still_in_progress = await manager.get(task.task_id)
    assert still_in_progress.status == TaskStatus.IN_PROGRESS.value
    plan_index = json.loads((tmp_path / "plans" / "index.json").read_text(encoding="utf-8"))
    assert "plan-b" not in plan_index["task_plans"]
    assert plan_index["tasks"][task.task_id]["latest_plan_id"] == "plan-a"
    assert len(_published_events(message_bus, TeamEvent.TASK_PLAN_REQUEST)) == 1
    leader_messages = await db.message.get_messages("plan_team", "leader")
    assert len(leader_messages) == 1


@pytest.mark.asyncio
@pytest.mark.level0
async def test_plan_mode_submit_plan_claims_unassigned_pending_task(db, message_bus, tmp_path):
    """An unassigned PENDING task is still claimed by the first autonomous submission."""
    await db.team.create_team(team_name="plan_team", display_name="Plan Team", leader_member_name="leader")
    await db.member.create_member(
        member_name="member1",
        team_name="plan_team",
        display_name="member1",
        agent_card=AgentCard().model_dump_json(),
        status="BUSY",
        mode=MemberMode.PLAN_MODE.value,
    )
    manager = TeamTaskManager(
        team_name="plan_team",
        member_name="member1",
        db=db,
        messager=message_bus,
        plans_dir=tmp_path / "plans",
        team_plan_id="plan_1",
    )
    task = await manager.add(title="Plan task", content="Do work")
    assert task.ok
    assert task.status == TaskStatus.PENDING.value
    assert task.assignee is None

    plan_path = tmp_path / "member_plan.md"
    plan_path.write_text("1. inspect\n2. implement\n", encoding="utf-8")
    result = await manager.submit_plan(task.task_id, plan_path=str(plan_path), work_config=LocalWorkConfig())

    assert result["success"] is True
    assert result["status"] == TaskStatus.PLANNING.value
    updated = await manager.get(task.task_id)
    assert updated.status == TaskStatus.PLANNING.value
    assert updated.assignee == "member1"


@pytest.mark.asyncio
@pytest.mark.level0
async def test_plan_mode_submit_plan_rejects_second_active_task(db, message_bus, tmp_path):
    """A plan-mode member holding an active task cannot plan a second one.

    Mirrors the claim tool: the second submission is refused with a readable
    reason, leaves the second task untouched and records nothing, while
    re-planning the task already held (re-submit after a reject) still works.
    """
    await db.team.create_team(team_name="plan_team", display_name="Plan Team", leader_member_name="leader")
    await db.member.create_member(
        member_name="member1",
        team_name="plan_team",
        display_name="member1",
        agent_card=AgentCard().model_dump_json(),
        status="BUSY",
        mode=MemberMode.PLAN_MODE.value,
    )
    manager = TeamTaskManager(
        team_name="plan_team",
        member_name="member1",
        db=db,
        messager=message_bus,
        plans_dir=tmp_path / "plans",
        team_plan_id="plan_1",
    )
    first = await manager.add(title="First task", content="Do the first work")
    second = await manager.add(title="Second task", content="Do the second work")
    assert first.ok and second.ok
    plan_path = tmp_path / "member_plan.md"
    plan_path.write_text("1. inspect\n2. implement\n", encoding="utf-8")

    submitted = await manager.submit_plan(
        first.task_id, plan_path=str(plan_path), plan_id="plan-first", work_config=LocalWorkConfig()
    )
    assert submitted["success"] is True
    assert submitted["status"] == TaskStatus.PLANNING.value

    refused = await manager.submit_plan(
        second.task_id, plan_path=str(plan_path), plan_id="plan-second", work_config=LocalWorkConfig()
    )

    assert refused["success"] is False
    assert "already has an active task" in refused["message"]
    assert first.task_id in refused["message"]
    assert "submitting a plan" in refused["message"]
    assert refused["status"] == TaskStatus.PENDING.value
    second_task = await manager.get(second.task_id)
    assert second_task.status == TaskStatus.PENDING.value
    assert second_task.assignee is None
    plan_index = json.loads((tmp_path / "plans" / "index.json").read_text(encoding="utf-8"))
    assert second.task_id not in plan_index["tasks"]
    assert "plan-second" not in plan_index["task_plans"]
    assert len(_published_events(message_bus, TeamEvent.TASK_PLAN_REQUEST)) == 1
    leader_messages = await db.message.get_messages("plan_team", "leader")
    assert len(leader_messages) == 1

    rejection = await manager.approve_plan(plan_id="plan-first", approved=False, leader_name="leader")
    assert rejection.ok
    replanned = await manager.submit_plan(
        first.task_id, plan_path=str(plan_path), plan_id="plan-first-v2", work_config=LocalWorkConfig()
    )
    assert replanned["success"] is True
    assert replanned["status"] == TaskStatus.PLANNING.value


@pytest.mark.asyncio
@pytest.mark.level0
async def test_plan_mode_submit_plan_reopens_once_active_task_completes(db, message_bus, tmp_path):
    """The refusal tracks the active set: an approved task blocks a new plan
    until it is completed, after which the next task can be planned."""
    await db.team.create_team(team_name="plan_team", display_name="Plan Team", leader_member_name="leader")
    await db.member.create_member(
        member_name="member1",
        team_name="plan_team",
        display_name="member1",
        agent_card=AgentCard().model_dump_json(),
        status="BUSY",
        mode=MemberMode.PLAN_MODE.value,
    )
    manager = TeamTaskManager(
        team_name="plan_team",
        member_name="member1",
        db=db,
        messager=message_bus,
        plans_dir=tmp_path / "plans",
        team_plan_id="plan_1",
    )
    first = await manager.add(title="First task", content="Do the first work")
    second = await manager.add(title="Second task", content="Do the second work")
    assert first.ok and second.ok
    plan_path = tmp_path / "member_plan.md"
    plan_path.write_text("1. inspect\n2. implement\n", encoding="utf-8")

    submitted = await manager.submit_plan(
        first.task_id, plan_path=str(plan_path), plan_id="plan-first", work_config=LocalWorkConfig()
    )
    assert submitted["success"] is True
    approved = await manager.approve_plan(plan_id="plan-first", approved=True, leader_name="leader")
    assert approved.ok
    in_progress = await manager.get(first.task_id)
    assert in_progress.status == TaskStatus.IN_PROGRESS.value

    while_busy = await manager.submit_plan(
        second.task_id, plan_path=str(plan_path), plan_id="plan-second", work_config=LocalWorkConfig()
    )
    assert while_busy["success"] is False
    assert "already has an active task" in while_busy["message"]
    assert first.task_id in while_busy["message"]
    second_task = await manager.get(second.task_id)
    assert second_task.status == TaskStatus.PENDING.value
    assert second_task.assignee is None

    completed = await manager.complete(first.task_id)
    assert completed.ok
    after_completion = await manager.submit_plan(
        second.task_id, plan_path=str(plan_path), plan_id="plan-second", work_config=LocalWorkConfig()
    )
    assert after_completion["success"] is True
    assert after_completion["status"] == TaskStatus.PLANNING.value
    planned_second = await manager.get(second.task_id)
    assert planned_second.status == TaskStatus.PLANNING.value
    assert planned_second.assignee == "member1"


@pytest.mark.asyncio
@pytest.mark.level0
async def test_plan_mode_approve_plan_rejects_second_active_task(db, message_bus, tmp_path):
    """Approving a plan is refused while its owner already holds another
    active task, so the owner never ends up with two active tasks.

    A plan rejection stays allowed because it changes no task status; once the
    other task leaves the active set the owner can re-plan and be approved.
    The second active task is created through leader-side ``assign`` (the
    leader tool checks the invariant at its own boundary, the manager does not)
    to reach the state the approval guard has to defend.
    """
    await db.team.create_team(team_name="plan_team", display_name="Plan Team", leader_member_name="leader")
    await db.member.create_member(
        member_name="member1",
        team_name="plan_team",
        display_name="member1",
        agent_card=AgentCard().model_dump_json(),
        status="BUSY",
        mode=MemberMode.PLAN_MODE.value,
    )
    manager = TeamTaskManager(
        team_name="plan_team",
        member_name="member1",
        db=db,
        messager=message_bus,
        plans_dir=tmp_path / "plans",
        team_plan_id="plan_1",
    )
    planned = await manager.add(title="Planned task", content="Do the planned work")
    other = await manager.add(title="Other task", content="Do the other work")
    assert planned.ok and other.ok
    plan_path = tmp_path / "member_plan.md"
    plan_path.write_text("1. inspect\n2. implement\n", encoding="utf-8")

    submitted = await manager.submit_plan(
        planned.task_id, plan_path=str(plan_path), plan_id="plan-a", work_config=LocalWorkConfig()
    )
    assert submitted["success"] is True
    assigned = await manager.assign(other.task_id, "member1")
    assert assigned.ok
    other_task = await manager.get(other.task_id)
    assert other_task.status == TaskStatus.PLANNING.value
    assert other_task.assignee == "member1"

    refused = await manager.approve_plan(plan_id="plan-a", approved=True, leader_name="leader")

    assert not refused.ok
    assert "already has an active task" in refused.reason
    assert other.task_id in refused.reason
    assert "approving the plan" in refused.reason
    still_planning = await manager.get(planned.task_id)
    assert still_planning.status == TaskStatus.PLANNING.value
    plan_index = json.loads((tmp_path / "plans" / "index.json").read_text(encoding="utf-8"))
    assert plan_index["task_plans"]["plan-a"]["decision"] == "pending"
    assert _published_events(message_bus, TeamEvent.TASK_PLAN_RESPONSE) == []

    rejection = await manager.approve_plan(plan_id="plan-a", approved=False, leader_name="leader")
    assert rejection.ok
    rejected_index = json.loads((tmp_path / "plans" / "index.json").read_text(encoding="utf-8"))
    assert rejected_index["task_plans"]["plan-a"]["decision"] == "reject"
    after_rejection = await manager.get(planned.task_id)
    assert after_rejection.status == TaskStatus.PLANNING.value

    cancelled = await manager.cancel(other.task_id)
    assert cancelled is not None
    assert cancelled.status == TaskStatus.CANCELLED.value
    replanned = await manager.submit_plan(
        planned.task_id, plan_path=str(plan_path), plan_id="plan-b", work_config=LocalWorkConfig()
    )
    assert replanned["success"] is True
    approved = await manager.approve_plan(plan_id="plan-b", approved=True, leader_name="leader")
    assert approved.ok
    approved_task = await manager.get(planned.task_id)
    assert approved_task.status == TaskStatus.IN_PROGRESS.value
    assert approved_task.assignee == "member1"


@pytest.mark.asyncio
@pytest.mark.level0
async def test_plan_mode_submit_plan_rejects_source_outside_allowed_roots(db, message_bus, tmp_path, tmp_path_factory):
    """submit_plan must not snapshot host files the member could not write.

    The plan source is restricted to the agent/team workspace, the project
    root, cwd, and managed plan storage, mirroring the fs sandbox. A member
    must not be able to use the tool as an arbitrary host-file read primitive.
    """
    await db.team.create_team(team_name="plan_team", display_name="Plan Team", leader_member_name="leader")
    await db.member.create_member(
        member_name="member1",
        team_name="plan_team",
        display_name="member1",
        agent_card=AgentCard().model_dump_json(),
        status="BUSY",
        mode=MemberMode.PLAN_MODE.value,
    )
    manager = TeamTaskManager(
        team_name="plan_team",
        member_name="member1",
        db=db,
        messager=message_bus,
        plans_dir=tmp_path / "plans",
        team_plan_id="plan_1",
    )
    created = await manager.add_graph(
        [TaskGraphSpec(title="Plan task", content="Do work", task_id="preassigned", assignee="member1")]
    )
    assert created.ok

    outside_dir = tmp_path_factory.mktemp("outside")
    outside_plan = outside_dir / "secret.md"
    outside_plan.write_text("# host secret\n", encoding="utf-8")

    result = await manager.submit_plan("preassigned", plan_path=str(outside_plan), work_config=LocalWorkConfig())

    assert result["success"] is False
    assert "outside the allowed plan roots" in result["message"]
    task = await manager.get("preassigned")
    assert task.status == TaskStatus.PENDING.value
    assert not (tmp_path / "plans" / "index.json").exists()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_plan_mode_submit_plan_rejects_dot_segment_escape(db, message_bus, tmp_path, tmp_path_factory):
    """``..`` segments are resolved before the root check, not treated as text."""
    await db.team.create_team(team_name="plan_team", display_name="Plan Team", leader_member_name="leader")
    await db.member.create_member(
        member_name="member1",
        team_name="plan_team",
        display_name="member1",
        agent_card=AgentCard().model_dump_json(),
        status="BUSY",
        mode=MemberMode.PLAN_MODE.value,
    )
    manager = TeamTaskManager(
        team_name="plan_team",
        member_name="member1",
        db=db,
        messager=message_bus,
        plans_dir=tmp_path / "plans",
        team_plan_id="plan_1",
    )
    created = await manager.add_graph(
        [TaskGraphSpec(title="Plan task", content="Do work", task_id="preassigned", assignee="member1")]
    )
    assert created.ok

    outside_dir = tmp_path_factory.mktemp("outside_dot")
    outside_plan = outside_dir / "secret.md"
    outside_plan.write_text("# host secret\n", encoding="utf-8")
    # Absolute path that only escapes via a dot segment.
    dotted = tmp_path / ".." / outside_dir.name / "secret.md"

    result = await manager.submit_plan("preassigned", plan_path=str(dotted), work_config=LocalWorkConfig())

    assert result["success"] is False
    assert "outside the allowed plan roots" in result["message"]
    assert (await manager.get("preassigned")).status == TaskStatus.PENDING.value


@pytest.mark.asyncio
@pytest.mark.level0
async def test_plan_mode_submit_plan_outside_root_does_not_reveal_existence(
    db, message_bus, tmp_path, tmp_path_factory
):
    """Outside paths report the root boundary, not whether the host file exists."""
    await db.team.create_team(team_name="plan_team", display_name="Plan Team", leader_member_name="leader")
    await db.member.create_member(
        member_name="member1",
        team_name="plan_team",
        display_name="member1",
        agent_card=AgentCard().model_dump_json(),
        status="BUSY",
        mode=MemberMode.PLAN_MODE.value,
    )
    manager = TeamTaskManager(
        team_name="plan_team",
        member_name="member1",
        db=db,
        messager=message_bus,
        plans_dir=tmp_path / "plans",
        team_plan_id="plan_1",
    )
    created = await manager.add_graph(
        [TaskGraphSpec(title="Plan task", content="Do work", task_id="preassigned", assignee="member1")]
    )
    assert created.ok

    outside_dir = tmp_path_factory.mktemp("outside_missing")
    missing = outside_dir / "not-there.md"
    existing = outside_dir / "present.md"
    existing.write_text("# host secret\n", encoding="utf-8")

    missing_result = await manager.submit_plan("preassigned", plan_path=str(missing), work_config=LocalWorkConfig())
    existing_result = await manager.submit_plan("preassigned", plan_path=str(existing), work_config=LocalWorkConfig())

    assert missing_result["success"] is False
    assert existing_result["success"] is False
    assert "outside the allowed plan roots" in missing_result["message"]
    assert "outside the allowed plan roots" in existing_result["message"]


@pytest.mark.asyncio
@pytest.mark.level0
async def test_plan_mode_submit_plan_accepts_managed_snapshot_path(db, message_bus, tmp_path):
    """A previously managed snapshot can be re-submitted as the plan source."""
    await db.team.create_team(team_name="plan_team", display_name="Plan Team", leader_member_name="leader")
    await db.member.create_member(
        member_name="member1",
        team_name="plan_team",
        display_name="member1",
        agent_card=AgentCard().model_dump_json(),
        status="BUSY",
        mode=MemberMode.PLAN_MODE.value,
    )
    manager = TeamTaskManager(
        team_name="plan_team",
        member_name="member1",
        db=db,
        messager=message_bus,
        plans_dir=tmp_path / "plans",
        team_plan_id="plan_1",
    )
    created = await manager.add_graph(
        [TaskGraphSpec(title="Plan task", content="Do work", task_id="preassigned", assignee="member1")]
    )
    assert created.ok

    snapshot = tmp_path / "plans" / "plan_1" / "tasks" / "preassigned" / "plans" / "old.md"
    snapshot.parent.mkdir(parents=True)
    snapshot.write_text("1. inspect\n", encoding="utf-8")

    result = await manager.submit_plan("preassigned", plan_path=str(snapshot), plan_id="new-plan", work_config=LocalWorkConfig())

    assert result["success"] is True
    copied_text = await asyncio.to_thread(Path(result["member_plan_md"]).read_text, encoding="utf-8")
    assert copied_text == "1. inspect\n"


@pytest.mark.asyncio
@pytest.mark.level0
async def test_plan_mode_submit_plan_accepts_relative_path(db, message_bus, tmp_path):
    """A relative plan path resolves against the agent cwd and is accepted."""
    await db.team.create_team(team_name="plan_team", display_name="Plan Team", leader_member_name="leader")
    await db.member.create_member(
        member_name="member1",
        team_name="plan_team",
        display_name="member1",
        agent_card=AgentCard().model_dump_json(),
        status="BUSY",
        mode=MemberMode.PLAN_MODE.value,
    )
    manager = TeamTaskManager(
        team_name="plan_team",
        member_name="member1",
        db=db,
        messager=message_bus,
        plans_dir=tmp_path / "plans",
        team_plan_id="plan_1",
    )
    created = await manager.add_graph(
        [TaskGraphSpec(title="Plan task", content="Do work", task_id="preassigned", assignee="member1")]
    )
    assert created.ok

    (tmp_path / "relative_plan.md").write_text("1. relative\n", encoding="utf-8")

    result = await manager.submit_plan("preassigned", plan_path="relative_plan.md", work_config=LocalWorkConfig())

    assert result["success"] is True
    assert (await manager.get("preassigned")).status == TaskStatus.PLANNING.value


@pytest.mark.asyncio
@pytest.mark.level0
async def test_plan_mode_submit_plan_copy_failure_leaves_task_pending(db, message_bus, tmp_path, monkeypatch):
    """A snapshot write failure returns success=False without moving the task."""
    await db.team.create_team(team_name="plan_team", display_name="Plan Team", leader_member_name="leader")
    await db.member.create_member(
        member_name="member1",
        team_name="plan_team",
        display_name="member1",
        agent_card=AgentCard().model_dump_json(),
        status="BUSY",
        mode=MemberMode.PLAN_MODE.value,
    )
    manager = TeamTaskManager(
        team_name="plan_team",
        member_name="member1",
        db=db,
        messager=message_bus,
        plans_dir=tmp_path / "plans",
        team_plan_id="plan_1",
    )
    created = await manager.add_graph(
        [TaskGraphSpec(title="Plan task", content="Do work", task_id="preassigned", assignee="member1")]
    )
    assert created.ok
    plan_path = tmp_path / "member_plan.md"
    plan_path.write_text("1. inspect\n", encoding="utf-8")

    def fail_snapshot(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(TeamTaskManager, "_snapshot_plan_source", staticmethod(fail_snapshot))

    result = await manager.submit_plan("preassigned", plan_path=str(plan_path), work_config=LocalWorkConfig())

    assert result["success"] is False
    assert "failed to snapshot" in result["message"]
    assert (await manager.get("preassigned")).status == TaskStatus.PENDING.value
    assert not (tmp_path / "plans" / "index.json").exists()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_plan_mode_submit_plan_rejects_symlink_escape(db, message_bus, tmp_path, tmp_path_factory):
    """A symlink inside the workspace must not expose a target outside it."""
    await db.team.create_team(team_name="plan_team", display_name="Plan Team", leader_member_name="leader")
    await db.member.create_member(
        member_name="member1",
        team_name="plan_team",
        display_name="member1",
        agent_card=AgentCard().model_dump_json(),
        status="BUSY",
        mode=MemberMode.PLAN_MODE.value,
    )
    manager = TeamTaskManager(
        team_name="plan_team",
        member_name="member1",
        db=db,
        messager=message_bus,
        plans_dir=tmp_path / "plans",
        team_plan_id="plan_1",
    )
    created = await manager.add_graph(
        [TaskGraphSpec(title="Plan task", content="Do work", task_id="preassigned", assignee="member1")]
    )
    assert created.ok

    outside_dir = tmp_path_factory.mktemp("outside_link")
    (outside_dir / "secret.md").write_text("# host secret\n", encoding="utf-8")
    link = tmp_path / "linked"
    try:
        link.symlink_to(outside_dir, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation not permitted on this platform")

    result = await manager.submit_plan("preassigned", plan_path=str(link / "secret.md"), work_config=LocalWorkConfig())

    assert result["success"] is False
    assert "outside the allowed plan roots" in result["message"]


@pytest.mark.asyncio
@pytest.mark.level0
async def test_plan_mode_submit_plan_replaces_target_symlink(db, message_bus, tmp_path, tmp_path_factory):
    """A symlink pre-created at the snapshot path must be replaced, not followed."""
    await db.team.create_team(team_name="plan_team", display_name="Plan Team", leader_member_name="leader")
    await db.member.create_member(
        member_name="member1",
        team_name="plan_team",
        display_name="member1",
        agent_card=AgentCard().model_dump_json(),
        status="BUSY",
        mode=MemberMode.PLAN_MODE.value,
    )
    manager = TeamTaskManager(
        team_name="plan_team",
        member_name="member1",
        db=db,
        messager=message_bus,
        plans_dir=tmp_path / "plans",
        team_plan_id="plan_1",
    )
    created = await manager.add_graph(
        [TaskGraphSpec(title="Plan task", content="Do work", task_id="preassigned", assignee="member1")]
    )
    assert created.ok

    outside_dir = tmp_path_factory.mktemp("outside_target")
    victim = outside_dir / "authorized_keys"
    victim.write_text("original\n", encoding="utf-8")
    target = tmp_path / "plans" / "plan_1" / "tasks" / "preassigned" / "plans" / "p1.md"
    target.parent.mkdir(parents=True)
    try:
        target.symlink_to(victim)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation not permitted on this platform")

    source = tmp_path / "member_plan.md"
    source.write_text("1. safe plan\n", encoding="utf-8")

    result = await manager.submit_plan("preassigned", plan_path=str(source), plan_id="p1", work_config=LocalWorkConfig())

    assert result["success"] is True
    victim_text = await asyncio.to_thread(victim.read_text, encoding="utf-8")
    target_text = await asyncio.to_thread(target.read_text, encoding="utf-8")
    assert victim_text == "original\n"
    assert target_text == "1. safe plan\n"
    assert not target.is_symlink()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_plan_mode_submit_plan_rejects_redirected_storage_directory(db, message_bus, tmp_path, tmp_path_factory):
    """A symlink on the plan storage path must not redirect writes outside."""
    await db.team.create_team(team_name="plan_team", display_name="Plan Team", leader_member_name="leader")
    await db.member.create_member(
        member_name="member1",
        team_name="plan_team",
        display_name="member1",
        agent_card=AgentCard().model_dump_json(),
        status="BUSY",
        mode=MemberMode.PLAN_MODE.value,
    )
    manager = TeamTaskManager(
        team_name="plan_team",
        member_name="member1",
        db=db,
        messager=message_bus,
        plans_dir=tmp_path / "plans",
        team_plan_id="plan_1",
    )
    created = await manager.add_graph(
        [TaskGraphSpec(title="Plan task", content="Do work", task_id="preassigned", assignee="member1")]
    )
    assert created.ok

    outside_dir = tmp_path_factory.mktemp("outside_redirect")
    redirect = tmp_path / "plans" / "plan_1" / "tasks" / "preassigned"
    redirect.parent.mkdir(parents=True)
    try:
        redirect.symlink_to(outside_dir, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation not permitted on this platform")

    source = tmp_path / "member_plan.md"
    source.write_text("1. safe plan\n", encoding="utf-8")

    result = await manager.submit_plan("preassigned", plan_path=str(source), work_config=LocalWorkConfig())

    assert result["success"] is False
    assert "redirected" in result["message"]
    assert not (outside_dir / "plans").exists()
    assert (await manager.get("preassigned")).status == TaskStatus.PENDING.value


@pytest.mark.asyncio
@pytest.mark.level0
async def test_plan_mode_submit_plan_root_lookup_failure_fails_closed(db, message_bus, tmp_path, monkeypatch):
    """If cwd roots cannot be read, only managed plan storage stays allowed."""
    await db.team.create_team(team_name="plan_team", display_name="Plan Team", leader_member_name="leader")
    await db.member.create_member(
        member_name="member1",
        team_name="plan_team",
        display_name="member1",
        agent_card=AgentCard().model_dump_json(),
        status="BUSY",
        mode=MemberMode.PLAN_MODE.value,
    )
    manager = TeamTaskManager(
        team_name="plan_team",
        member_name="member1",
        db=db,
        messager=message_bus,
        plans_dir=tmp_path / "plans",
        team_plan_id="plan_1",
    )
    created = await manager.add_graph(
        [TaskGraphSpec(title="Plan task", content="Do work", task_id="preassigned", assignee="member1")]
    )
    assert created.ok

    import openjiuwen.core.sys_operation.cwd as cwd_module

    def boom():
        raise RuntimeError("cwd state unavailable")

    monkeypatch.setattr(cwd_module, "get_workspace", boom)
    source = tmp_path / "member_plan.md"
    source.write_text("1. safe plan\n", encoding="utf-8")

    result = await manager.submit_plan("preassigned", plan_path=str(source), work_config=LocalWorkConfig())

    assert result["success"] is False
    assert "outside the allowed plan roots" in result["message"]


@pytest.mark.asyncio
async def test_duplicate_plan_submission_preserves_published_snapshot(db, message_bus, tmp_path: Path) -> None:
    """Two manager instances share publication rights for the same plan index."""
    await db.team.create_team(team_name="plan_team", display_name="Plan Team", leader_member_name="leader")
    await db.member.create_member(
        member_name="member1", team_name="plan_team", display_name="Member",
        agent_card=AgentCard().model_dump_json(), status="BUSY", mode=MemberMode.PLAN_MODE.value,
    )
    plans_dir = tmp_path / "plans"
    first = TeamTaskManager("plan_team", "member1", db, message_bus, plans_dir=plans_dir)
    duplicate = TeamTaskManager("plan_team", "member1", db, message_bus, plans_dir=plans_dir)
    created = await first.add_graph([
        TaskGraphSpec(title="Plan task", content="Do work", task_id="task", assignee="member1"),
    ])
    assert created.ok
    paths = [tmp_path / "first.md", tmp_path / "duplicate.md"]
    for path in paths:
        path.write_text(path.stem, encoding="utf-8")
    config = LocalWorkConfig()
    results = await asyncio.gather(
        first.submit_plan("task", str(paths[0]), "same-plan", work_config=config),
        duplicate.submit_plan("task", str(paths[1]), "same-plan", work_config=config),
    )
    assert sum(result["success"] for result in results) == 1
    winner = 0 if results[0]["success"] else 1
    record = duplicate.get_plan_record("same-plan")
    assert Path(record["member_plan_md"]).read_text(encoding="utf-8") == paths[winner].stem
    assert record["source_plan_path"] == str(paths[winner].resolve())
    assert (await first.approve_plan("same-plan")).ok


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", ["restricted", "uninitialized", "unavailable"])
async def test_plan_sources_follow_member_policy(
    db, message_bus, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, policy: str,
) -> None:
    """The effective local filesystem policy constrains project sources."""
    from openjiuwen.core.sys_operation import cwd

    await db.team.create_team(team_name="plan_team", display_name="Plan Team", leader_member_name="leader")
    await db.member.create_member(
        member_name="member1", team_name="plan_team", display_name="Member",
        agent_card=AgentCard().model_dump_json(), status="BUSY", mode=MemberMode.PLAN_MODE.value,
    )
    plans_dir = tmp_path / "managed"
    allowed_dir = tmp_path / "member"
    plans_dir.mkdir()
    allowed_dir.mkdir()
    config = LocalWorkConfig(restrict_to_sandbox=True, sandbox_root=[str(allowed_dir)])
    manager = TeamTaskManager("plan_team", "member1", db, message_bus, plans_dir=plans_dir)
    created = await manager.add_graph([
        TaskGraphSpec(title="Plan task", content="Do work", task_id="task", assignee="member1"),
    ])
    assert created.ok
    cwd.init_cwd(str(tmp_path))
    if policy == "uninitialized":
        cwd._cwd_state.set(None)
        monkeypatch.chdir(tmp_path)
    elif policy == "unavailable":
        config = None
    outside = tmp_path / "project.md"
    outside.write_text("project", encoding="utf-8")
    refused = await manager.submit_plan("task", str(outside), work_config=config)
    assert not refused["success"]
    assert "outside the allowed plan roots" in refused["message"]
    source = (allowed_dir if policy == "restricted" else plans_dir) / "plan.md"
    source.write_text("approved source", encoding="utf-8")
    assert (await manager.submit_plan("task", str(source), work_config=config))["success"]


@pytest.mark.asyncio
@pytest.mark.level0
async def test_in_progress_task_rejects_new_dependency(db, message_bus, tmp_path):
    """An IN_PROGRESS task is being executed, so it cannot gain a new prerequisite."""
    await db.team.create_team(team_name="dep_team", display_name="DT", leader_member_name="leader")
    await db.member.create_member(
        member_name="member1",
        team_name="dep_team",
        display_name="member1",
        agent_card=AgentCard().model_dump_json(),
        status="READY",
        mode=MemberMode.BUILD_MODE.value,
    )
    manager = TeamTaskManager(
        team_name="dep_team", member_name="member1", db=db, messager=message_bus, plans_dir=tmp_path / "plans"
    )
    await manager.add_graph(
        [
            TaskGraphSpec(title="running", content="c", task_id="r", assignee="member1"),
            TaskGraphSpec(title="prereq", content="c", task_id="pre"),
        ]
    )
    assert (await manager.start_task("r")).ok
    assert (await manager.get("r")).status == TaskStatus.IN_PROGRESS.value

    # Wiring "r depends on pre" is rejected — r is already executing.
    result = await manager.add_dependencies("r", ["pre"])
    assert not result.ok


@pytest.mark.asyncio
@pytest.mark.level0
async def test_list_tasks_with_deps_avoids_n_plus_1(task_manager, monkeypatch):
    """list_tasks_with_deps fetches all deps in one batch query, never per-task.

    Regression guard for the N+1 that made view_task O(tasks) queries: it must
    call get_team_dependencies exactly once and get_task_dependencies zero
    times, regardless of how many tasks are on the board.
    """
    t1 = await task_manager.add(title="T1", content="c1")
    t2 = await task_manager.add(title="T2", content="c2")
    t3 = await task_manager.add(title="T3", content="c3", dependencies=[t1.task_id, t2.task_id])

    dao = task_manager.db.task
    per_task_calls = 0
    batch_calls = 0
    orig_per_task = dao.get_task_dependencies
    orig_batch = dao.get_team_dependencies

    async def spy_per_task(task_id):
        nonlocal per_task_calls
        per_task_calls += 1
        return await orig_per_task(task_id)

    async def spy_batch(team_name):
        nonlocal batch_calls
        batch_calls += 1
        return await orig_batch(team_name)

    monkeypatch.setattr(dao, "get_task_dependencies", spy_per_task)
    monkeypatch.setattr(dao, "get_team_dependencies", spy_batch)

    result = await task_manager.list_tasks_with_deps()

    assert batch_calls == 1
    assert per_task_calls == 0
    # Grouping is correct: t3 blocked by both deps; t1/t2 have none.
    by_id = {s.task_id: s for s in result.tasks}
    assert set(by_id[t3.task_id].blocked_by) == {t1.task_id, t2.task_id}
    assert by_id[t1.task_id].blocked_by == []
    assert by_id[t2.task_id].blocked_by == []


@pytest.mark.asyncio
@pytest.mark.level0
async def test_count_tasks_terminality(task_manager):
    """count_tasks_terminality returns (total, non_terminal) in one aggregate query."""
    dao = task_manager.db.task
    team = "test_team"

    assert await dao.count_tasks_terminality(team) == (0, 0)

    t1 = await task_manager.add(title="T1", content="c")
    await task_manager.add(title="T2", content="c")
    # Two pending tasks -> both non-terminal.
    assert await dao.count_tasks_terminality(team) == (2, 2)

    assert await task_manager.claim(t1.task_id)
    await task_manager.complete(t1.task_id)
    # One completed (terminal) + one pending -> total 2, non_terminal 1.
    assert await dao.count_tasks_terminality(team) == (2, 1)


@pytest.mark.asyncio
@pytest.mark.level0
async def test_get_dependent_task_ids_single_query(task_manager):
    """get_dependent_task_ids returns every downstream task id from the edge table."""
    a = await task_manager.add(title="A", content="ca")
    b = await task_manager.add(title="B", content="cb", dependencies=[a.task_id])
    c = await task_manager.add(title="C", content="cc", dependencies=[a.task_id])

    downstream = await task_manager.db.task.get_dependent_task_ids(a.task_id)
    assert set(downstream) == {b.task_id, c.task_id}
    # A leaf task nobody depends on has no downstream ids.
    assert await task_manager.db.task.get_dependent_task_ids(b.task_id) == []


@pytest.mark.asyncio
@pytest.mark.level0
async def test_get_task_detail_reports_blocks_and_blocked_by(task_manager):
    """get_task_detail: blocks = downstream tasks, blocked_by = unresolved deps."""
    a = await task_manager.add(title="A", content="ca")
    b = await task_manager.add(title="B", content="cb", dependencies=[a.task_id])

    detail_a = await task_manager.get_task_detail(a.task_id)
    assert detail_a is not None
    assert detail_a.blocks == [b.task_id]
    assert detail_a.blocked_by == []

    detail_b = await task_manager.get_task_detail(b.task_id)
    assert detail_b is not None
    assert detail_b.blocked_by == [a.task_id]
    assert detail_b.blocks == []


@pytest_asyncio.fixture
async def member2(task_manager, db):
    """Create a second BUILD_MODE member 'member2' in test_team.

    Depends on ``task_manager`` so the team and first member exist before
    the second member row is inserted.
    """
    await db.member.create_member(
        member_name="member2",
        team_name="test_team",
        display_name="member2",
        agent_card=AgentCard().model_dump_json(),
        status=MemberStatus.BUSY.value,
        mode=MemberMode.BUILD_MODE.value,
    )
    return "member2"


@pytest.mark.asyncio
@pytest.mark.level0
async def test_get_other_active_task_id_finds_other_and_excludes_self(task_manager):
    """get_other_active_task_id returns the task_id of a member's other
    active task and excludes the task being (re)acted on itself."""
    task_a = await task_manager.add(title="A", content="c")
    assert (await task_manager.assign(task_a.task_id, "member1")).ok

    found = await task_manager.get_other_active_task_id("member1", exclude_task_id="another-id")
    assert found == task_a.task_id

    # Excluding the only active task returns None — an idempotent re-claim /
    # re-assign of the same task must not be flagged as a conflict.
    assert await task_manager.get_other_active_task_id("member1", exclude_task_id=task_a.task_id) is None


@pytest.mark.asyncio
@pytest.mark.level0
async def test_get_other_active_task_id_none_without_active(task_manager, member2):
    """A member holding no active task yields None."""
    assert await task_manager.get_other_active_task_id("member2", exclude_task_id="x") is None


@pytest.mark.asyncio
@pytest.mark.level0
async def test_reassign_transfers_task_and_revokes_old_assignee(task_manager, member2, message_bus):
    """Transfer an active task as directed pending without releasing ownership."""
    task = await task_manager.add(title="T", content="c")
    assert (await task_manager.assign(task.task_id, "member1")).ok
    message_bus.publish.reset_mock()

    result = await task_manager.reassign(task.task_id, "member2")
    assert result.ok

    refreshed = await task_manager.get(task.task_id)
    assert refreshed.assignee == "member2"
    assert refreshed.status == TaskStatus.PENDING.value
    assert not (await task_manager.claim(task.task_id)).ok

    revoked = _published_events(message_bus, TeamEvent.TASK_REVOKED)
    assert len(revoked) == 1
    assert revoked[0].payload["task_id"] == task.task_id
    assert revoked[0].payload["member_name"] == "member1"

    claimed = _published_events(message_bus, TeamEvent.TASK_CLAIMED)
    assert any(c.payload["member_name"] == "member2" for c in claimed)

    # Atomic swap: no reset means no spurious TASK_RELEASED for idle teammates.
    assert _published_events(message_bus, TeamEvent.TASK_RELEASED) == []


@pytest.mark.asyncio
@pytest.mark.level0
async def test_reassign_from_departed_owner_lands_directed_pending(
    task_manager, member2, db, message_bus
):
    """A working task handed off a shut-down owner becomes pending under the
    replacement — never an ownerless claimable-pool row, and never a fake
    in_progress the replacement has not started."""
    task = await task_manager.add(title="T", content="c")
    assert (await task_manager.assign(task.task_id, "member1")).ok
    # Legal shutdown path: BUSY -> shutdown_requested -> shut_down.
    assert await db.member.update_member_status(
        "member1", "test_team", MemberStatus.SHUTDOWN_REQUESTED.value
    )
    assert await db.member.update_member_status(
        "member1", "test_team", MemberStatus.SHUTDOWN.value
    )
    message_bus.publish.reset_mock()

    result = await task_manager.reassign(task.task_id, "member2")
    assert result.ok, result.reason

    refreshed = await task_manager.get(task.task_id)
    assert refreshed.assignee == "member2"
    assert refreshed.status == TaskStatus.PENDING.value

    assert _published_events(message_bus, TeamEvent.TASK_RELEASED) == []
    revoked = _published_events(message_bus, TeamEvent.TASK_REVOKED)
    assert [e.payload["member_name"] for e in revoked] == ["member1"]
    claimed = _published_events(message_bus, TeamEvent.TASK_CLAIMED)
    assert any(c.payload["member_name"] == "member2" for c in claimed)

    # Another teammate cannot steal the directed pending assignment.
    steal = await task_manager.claim(task.task_id)
    assert not steal.ok
    still = await task_manager.get(task.task_id)
    assert still.assignee == "member2"
    assert still.status == TaskStatus.PENDING.value


@pytest.mark.asyncio
@pytest.mark.level0
async def test_reassign_from_legacy_shutdown_label_lands_directed_pending(
    task_manager, member2, db, message_bus
):
    """Legacy / fixture rows may store the enum *name* ``SHUTDOWN``.

    ``"SHUTDOWN".lower()`` is ``"shutdown"``, which is not the canonical
    value ``"shut_down"``. Parsing must still recognize the owner as
    departed so reassign takes the directed-pending path.
    """
    from openjiuwen.agent_teams.tools.models import TeamMember
    from sqlalchemy import update

    task = await task_manager.add(title="T", content="c")
    assert (await task_manager.assign(task.task_id, "member1")).ok
    # Bypass transition validation: write the historical label directly.
    async with db.member._sessions.write() as session:
        await session.execute(
            update(TeamMember)
            .where(
                TeamMember.member_name == "member1",
                TeamMember.team_name == "test_team",
            )
            .values(status="SHUTDOWN")
        )
        await session.commit()
    message_bus.publish.reset_mock()

    result = await task_manager.reassign(task.task_id, "member2")
    assert result.ok, result.reason

    refreshed = await task_manager.get(task.task_id)
    assert refreshed.assignee == "member2"
    assert refreshed.status == TaskStatus.PENDING.value
    assert _published_events(message_bus, TeamEvent.TASK_RELEASED) == []


@pytest.mark.asyncio
@pytest.mark.level0
async def test_reassign_assigned_but_not_started_task_keeps_it_pending(task_manager, member2, message_bus):
    """An assigned-but-not-yet-started task can be handed over, and stays put.

    This is the scheduled mode's resting state (``PENDING`` with an assignee,
    waiting for the scheduler to start it) and the cheapest possible handover
    — nobody is working, so nothing is discarded. The swap must not start the
    task, and must not drop it back into the claimable pool.
    """
    result = await task_manager.add_graph(
        [TaskGraphSpec(title="T", content="c", task_id="t1", assignee="member1")]
    )
    assert result.ok
    assert result.tasks[0].status == TaskStatus.PENDING.value
    message_bus.publish.reset_mock()

    assert (await task_manager.reassign("t1", "member2")).ok

    refreshed = await task_manager.get("t1")
    assert refreshed.assignee == "member2"
    assert refreshed.status == TaskStatus.PENDING.value

    revoked = _published_events(message_bus, TeamEvent.TASK_REVOKED)
    assert [e.payload["member_name"] for e in revoked] == ["member1"]
    claimed = _published_events(message_bus, TeamEvent.TASK_CLAIMED)
    assert any(c.payload["member_name"] == "member2" for c in claimed)
    # Still owned throughout — it never re-entered the claimable pool.
    assert _published_events(message_bus, TeamEvent.TASK_RELEASED) == []


@pytest.mark.asyncio
@pytest.mark.level1
async def test_reassign_task_in_review_is_refused(task_manager, member2, message_bus):
    """A task inside the verify gate is not reassignable.

    ``IN_REVIEW`` has an artifact bound to the current owner (the submitted
    work a reviewer is judging); swapping the owner underneath would attribute
    it to someone who never produced it.
    """
    task = await task_manager.add(title="T", content="c")
    assert (await task_manager.assign(task.task_id, "member1")).ok
    assert await task_manager.db.task.update_task_status(task.task_id, TaskStatus.IN_REVIEW.value)
    message_bus.publish.reset_mock()

    result = await task_manager.reassign(task.task_id, "member2")
    assert not result.ok

    refreshed = await task_manager.get(task.task_id)
    assert refreshed.assignee == "member1"
    assert refreshed.status == TaskStatus.IN_REVIEW.value
    assert _published_events(message_bus, TeamEvent.TASK_REVOKED) == []


@pytest.mark.asyncio
@pytest.mark.level1
async def test_reassign_missing_new_member_leaves_task_intact(task_manager, message_bus):
    """A reassign to an unknown member must not strand the task as an
    ownerless PENDING: the current owner and IN_PROGRESS status stay, and no
    TASK_REVOKED is emitted."""
    task = await task_manager.add(title="T", content="c")
    assert (await task_manager.assign(task.task_id, "member1")).ok

    result = await task_manager.reassign(task.task_id, "ghost")
    assert not result.ok

    refreshed = await task_manager.get(task.task_id)
    assert refreshed.assignee == "member1"
    assert refreshed.status == TaskStatus.IN_PROGRESS.value
    assert _published_events(message_bus, TeamEvent.TASK_REVOKED) == []


@pytest.mark.asyncio
@pytest.mark.level0
async def test_cancel_claimed_task_notifies_assignee(task_manager, message_bus):
    """Cancelling a claimed task fires TASK_CANCELLED carrying the (former)
    assignee, so its dispatcher can steer it off — no member-wide cancel."""
    task = await task_manager.add(title="T", content="c")
    assert (await task_manager.assign(task.task_id, "member1")).ok
    message_bus.publish.reset_mock()

    cancelled = await task_manager.cancel(task.task_id)
    assert cancelled is not None

    events = _published_events(message_bus, TeamEvent.TASK_CANCELLED)
    assert len(events) == 1
    assert events[0].payload["task_id"] == task.task_id
    assert events[0].payload["member_name"] == "member1"


@pytest.mark.asyncio
@pytest.mark.level0
async def test_update_claimed_task_keeps_claim_and_notifies(task_manager, message_bus):
    """Editing an IN_PROGRESS task now succeeds (no reset) and fires TASK_UPDATED
    carrying the current owner, so the assignee is told to re-read. The task
    stays in progress under the same member."""
    task = await task_manager.add(title="T", content="c")
    assert (await task_manager.assign(task.task_id, "member1")).ok
    message_bus.publish.reset_mock()

    result = await task_manager.update_task(task.task_id, content="revised")
    assert result.ok

    refreshed = await task_manager.get(task.task_id)
    assert refreshed.status == TaskStatus.IN_PROGRESS.value
    assert refreshed.assignee == "member1"
    assert refreshed.content == "revised"

    events = _published_events(message_bus, TeamEvent.TASK_UPDATED)
    assert len(events) == 1
    assert events[0].payload["task_id"] == task.task_id
    assert events[0].payload["member_name"] == "member1"


@pytest.mark.asyncio
@pytest.mark.level0
async def test_update_task_event_carries_post_write_status(task_manager, message_bus):
    """TASK_UPDATED carries the post-write status, so a consumer whose view
    missed a transition resyncs from the event instead of re-querying."""
    task = await task_manager.add(title="T", content="c")
    assert (await task_manager.assign(task.task_id, "member1")).ok
    message_bus.publish.reset_mock()

    result = await task_manager.update_task(task.task_id, title="Revised")
    assert result.ok

    events = _published_events(message_bus, TeamEvent.TASK_UPDATED)
    assert len(events) == 1
    assert events[0].payload["status"] == TaskStatus.IN_PROGRESS.value
    assert events[0].payload["member_name"] == "member1"

    message_bus.publish.reset_mock()
    pending = await task_manager.add(title="P", content="c")
    assert (await task_manager.update_task(pending.task_id, content="edited")).ok

    events = _published_events(message_bus, TeamEvent.TASK_UPDATED)
    assert len(events) == 1
    assert events[0].payload["status"] == TaskStatus.PENDING.value


# ---------------------------------------------------------------------------
# F_118 / D7: the author's completion note is persisted on the task row
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.level0
async def test_complete_persists_note_on_the_row(task_manager):
    task = await task_manager.add(title="T", content="c")
    assert await task_manager.claim(task.task_id)

    result = await task_manager.complete(task.task_id, note="artifact at out/report.md")

    assert result.ok
    detail = await task_manager.get_task_detail(task.task_id)
    assert detail.note == "artifact at out/report.md"
    assert detail.status == TaskStatus.COMPLETED.value


@pytest.mark.asyncio
@pytest.mark.level0
async def test_submit_for_review_persists_note_too(task_manager, monkeypatch):
    """The review note and delivery version reflect the row committed by the DAO."""
    graph = await task_manager.add_graph(
        [
            TaskGraphSpec(
                title="T",
                content="c",
                task_id="r1",
                assignee=task_manager.member_name,
                reviewer=({"type": "verifier", "reviewer_id": "v1", "instruction": ""},),
            )
        ]
    )
    assert graph.ok
    assert await task_manager.claim("r1")
    delivered = []
    task_manager.set_task_acceptance_listener(
        AsyncMock(), on_delivery=lambda task_id, version: delivered.append((task_id, version)),
    )
    task_dao = task_manager.db.task
    submit = task_dao.submit_for_review

    async def submit_after_edit(task_id, **kwargs):
        assert await task_dao.update_task(task_id, content="revised while submitting") is not None
        return await submit(task_id, **kwargs)

    monkeypatch.setattr(task_dao, "submit_for_review", submit_after_edit)
    result = await task_manager.complete("r1", note="see pr #12")

    assert result.ok
    detail = await task_manager.get_task_detail("r1")
    assert detail.status == TaskStatus.IN_REVIEW.value
    assert detail.note == "see pr #12"
    committed = await task_dao.get_task("r1")
    assert delivered == [("r1", f"{committed.revision}:{committed.review_round}")]


@pytest.mark.asyncio
@pytest.mark.level1
async def test_get_tasks_by_ids_skips_unknown_ids(task_manager):
    a = await task_manager.add(title="A", content="c")
    b = await task_manager.add(title="B", content="c")

    rows = await task_manager.db.task.get_tasks_by_ids([a.task_id, "nope", b.task_id])

    assert {row.task_id for row in rows} == {a.task_id, b.task_id}
    assert await task_manager.db.task.get_tasks_by_ids([]) == []


# ---------------------------------------------------------------------------
# F_119: completion summary beside the note; both cleared when ownership moves
# ---------------------------------------------------------------------------


async def _reviewed_task_back_in_progress(task_manager, db, message_bus, *, summary: str, note: str) -> str:
    """Submit a reviewed task with a summary / note, then fail its review so it is IN_PROGRESS again."""
    graph = await task_manager.add_graph(
        [
            TaskGraphSpec(
                title="T",
                content="c",
                task_id="r2",
                assignee=task_manager.member_name,
                reviewer=({"type": "verifier", "reviewer_id": "v1", "instruction": ""},),
            )
        ]
    )
    assert graph.ok
    assert await task_manager.claim("r2")
    assert (await task_manager.complete("r2", summary=summary, note=note)).ok
    reviewer = TeamTaskManager(team_name="test_team", member_name="v1", db=db, messager=message_bus)
    assert (await reviewer.verify_task("r2", "fail", "redo")).ok
    assert (await task_manager.get("r2")).status == TaskStatus.IN_PROGRESS.value
    return "r2"


@pytest.mark.asyncio
@pytest.mark.level0
async def test_complete_persists_summary_beside_note(task_manager):
    task = await task_manager.add(title="T", content="c")
    assert await task_manager.claim(task.task_id)

    result = await task_manager.complete(task.task_id, summary="report at out/r.md", note="full detail")

    assert result.ok
    detail = await task_manager.get_task_detail(task.task_id)
    assert detail.summary == "report at out/r.md"
    assert detail.note == "full detail"


@pytest.mark.asyncio
@pytest.mark.level1
async def test_resubmission_keeps_fields_that_are_not_given(task_manager, db, message_bus):
    task_id = await _reviewed_task_back_in_progress(
        task_manager,
        db,
        message_bus,
        summary="first summary",
        note="first note",
    )

    assert (await task_manager.complete(task_id, note="revised note")).ok

    row = await task_manager.get(task_id)
    assert row.summary == "first summary"
    assert row.note == "revised note"


@pytest.mark.asyncio
@pytest.mark.level1
async def test_summary_is_stored_in_full(task_manager):
    task = await task_manager.add(title="T", content="c")
    assert await task_manager.claim(task.task_id)
    long_summary = "x" * 500

    assert (await task_manager.complete(task.task_id, summary=long_summary)).ok

    assert (await task_manager.get(task.task_id)).summary == long_summary


@pytest.mark.asyncio
@pytest.mark.level0
async def test_reassign_clears_summary_and_note(task_manager, member2, db, message_bus):
    """A new owner starts without the prior owner's completion text."""
    task_id = await _reviewed_task_back_in_progress(task_manager, db, message_bus, summary="s", note="n")

    assert (await task_manager.reassign(task_id, "member2")).ok

    row = await task_manager.get(task_id)
    assert row.assignee == "member2"
    assert row.status == TaskStatus.PENDING.value
    assert row.summary is None
    assert row.note is None


@pytest.mark.asyncio
@pytest.mark.level1
async def test_reassign_cas_miss_leaves_completion_text(task_manager, db, message_bus):
    task_id = await _reviewed_task_back_in_progress(task_manager, db, message_bus, summary="s", note="n")

    swapped = await task_manager.db.task.reassign_task(task_id, "someone-else", "member2")

    assert swapped is False
    row = await task_manager.get(task_id)
    assert (row.summary, row.note) == ("s", "n")


@pytest.mark.asyncio
@pytest.mark.level0
async def test_reset_clears_summary_and_note_even_in_review(task_manager):
    graph = await task_manager.add_graph(
        [
            TaskGraphSpec(
                title="T",
                content="c",
                task_id="r3",
                assignee=task_manager.member_name,
                reviewer=({"type": "verifier", "reviewer_id": "v1", "instruction": ""},),
            )
        ]
    )
    assert graph.ok
    assert await task_manager.claim("r3")
    assert (await task_manager.complete("r3", summary="s", note="n")).ok
    assert (await task_manager.get("r3")).status == TaskStatus.IN_REVIEW.value

    assert (await task_manager.reset("r3")).ok

    row = await task_manager.get("r3")
    assert row.assignee is None
    assert row.summary is None
    assert row.note is None


@pytest.mark.asyncio
@pytest.mark.level1
async def test_content_update_keeps_summary_and_note(task_manager, db, message_bus):
    task_id = await _reviewed_task_back_in_progress(task_manager, db, message_bus, summary="s", note="n")

    await task_manager.update_task(task_id, content="revised content")

    row = await task_manager.get(task_id)
    assert (row.summary, row.note) == ("s", "n")


@pytest.mark.level1
def test_dispatch_mode_is_exposed_read_only(db, message_bus):
    manager = TeamTaskManager(
        team_name="test_team",
        member_name="member1",
        db=db,
        messager=message_bus,
        dispatch_mode="scheduled",
    )

    assert manager.dispatch_mode == "scheduled"


@pytest.mark.asyncio
@pytest.mark.level1
async def test_has_open_tasks_counts_only_non_terminal_tasks(task_manager):
    assert not await task_manager.has_open_tasks()

    await task_manager.add_graph(
        [
            TaskGraphSpec(title="done", content="c", task_id="done"),
            TaskGraphSpec(title="dropped", content="c", task_id="dropped"),
        ]
    )
    assert await task_manager.has_open_tasks()

    assert await task_manager.claim("done")
    assert (await task_manager.complete("done")).ok
    assert await task_manager.cancel("dropped") is not None
    assert not await task_manager.has_open_tasks()

    await task_manager.add_graph([TaskGraphSpec(title="review", content="c", task_id="review")])
    assert await task_manager.claim("review")
    assert await task_manager.db.task.update_task_status("review", TaskStatus.IN_REVIEW.value)
    assert await task_manager.has_open_tasks()
    assert await task_manager.board_counts() == (3, 1)

    assert await task_manager.db.task.update_task_status("review", TaskStatus.COMPLETED.value)
    await task_manager.add_graph(
        [
            TaskGraphSpec(title="next", content="c", task_id="next", depends_on=("later",)),
            TaskGraphSpec(title="later", content="c", task_id="later"),
        ]
    )
    assert await task_manager.has_open_tasks()


@pytest.mark.asyncio
@pytest.mark.level0
@pytest.mark.usefixtures("member2")
@pytest.mark.parametrize(
    "departed_status",
    [MemberStatus.SHUTDOWN.value, MemberStatus.SHUTDOWN_REQUESTED.value],
)
async def test_claim_rejects_departed_member_and_keeps_task_pending(
    task_manager, db, message_bus, departed_status
):
    """Shut-down or shutting-down members cannot claim new tasks (#4132)."""
    task = await task_manager.add(title="job", content="work")
    assert await db.member.update_member_status(
        "member1", "test_team", MemberStatus.SHUTDOWN_REQUESTED.value
    )
    if departed_status == MemberStatus.SHUTDOWN.value:
        assert await db.member.update_member_status("member1", "test_team", departed_status)

    result = await task_manager.claim(task.task_id)
    assert not result.ok
    assert departed_status in result.reason

    after = await task_manager.get(task.task_id)
    assert after.status == TaskStatus.PENDING.value
    assert after.assignee is None

    # Another active member can still claim the untouched task.
    other_manager = TeamTaskManager(
        team_name="test_team",
        member_name="member2",
        db=db,
        messager=message_bus,
    )
    other_claim = await other_manager.claim(task.task_id)
    assert other_claim.ok, other_claim.reason


@pytest.mark.asyncio
@pytest.mark.level0
@pytest.mark.parametrize(
    "departed_status",
    [MemberStatus.SHUTDOWN.value, MemberStatus.SHUTDOWN_REQUESTED.value],
)
async def test_start_task_and_assigned_claim_reject_departed_member(
    task_manager, db, departed_status
):
    """Pre-assigned PENDING tasks cannot be started or claimed after member shutdown (#4132)."""
    graph = await task_manager.add_graph(
        [TaskGraphSpec(title="scheduled", content="c", task_id="sched-1", assignee="member1")]
    )
    assert graph.ok
    assert await db.member.update_member_status(
        "member1", "test_team", MemberStatus.SHUTDOWN_REQUESTED.value
    )
    if departed_status == MemberStatus.SHUTDOWN.value:
        assert await db.member.update_member_status("member1", "test_team", departed_status)

    start_res = await task_manager.start_task("sched-1")
    assert not start_res.ok
    assert departed_status in start_res.reason

    claim_res = await task_manager.claim("sched-1")
    assert not claim_res.ok
    assert departed_status in claim_res.reason

    after = await task_manager.get("sched-1")
    assert after.status == TaskStatus.PENDING.value
    assert after.assignee == "member1"


@pytest.mark.asyncio
@pytest.mark.level1
async def test_start_task_still_allows_dormant_member(task_manager, db):
    """DORMANT members are not departed and remain eligible for scheduled start_task."""
    graph = await task_manager.add_graph(
        [TaskGraphSpec(title="wake", content="c", task_id="wake-1", assignee="member1")]
    )
    assert graph.ok
    assert await db.member.update_member_status(
        "member1", "test_team", MemberStatus.SHUTDOWN_REQUESTED.value
    )
    assert await db.member.update_member_status(
        "member1", "test_team", MemberStatus.DORMANT.value
    )

    start_res = await task_manager.start_task("wake-1")
    assert start_res.ok, start_res.reason
    after = await task_manager.get("wake-1")
    assert after.status == TaskStatus.IN_PROGRESS.value


@pytest.mark.asyncio
@pytest.mark.level0
async def test_claim_rejects_when_shutdown_requested_interleaves_before_cas(
    task_manager, db, monkeypatch
):
    """Atomic DAO guard blocks claim if SHUTDOWN_REQUESTED lands after get_member."""
    task = await task_manager.add(title="race-job", content="unassigned work")
    orig_claim_task = db.task.claim_task

    async def interleaving_claim(task_id: str, member_name: str, **kwargs):
        assert await db.member.update_member_status(
            "member1", "test_team", MemberStatus.SHUTDOWN_REQUESTED.value
        )
        return await orig_claim_task(task_id, member_name, **kwargs)

    monkeypatch.setattr(db.task, "claim_task", interleaving_claim)
    res = await task_manager.claim(task.task_id)
    assert not res.ok
    assert MemberStatus.SHUTDOWN_REQUESTED.value in res.reason

    after = await task_manager.get(task.task_id)
    assert after.status == TaskStatus.PENDING.value
    assert after.assignee is None


@pytest.mark.asyncio
@pytest.mark.level0
async def test_start_task_and_assigned_claim_reject_interleaved_shutdown_request(
    task_manager, db, monkeypatch
):
    """Atomic DAO guard blocks start_task and pre-assigned claim under interleaved shutdown."""
    graph = await task_manager.add_graph(
        [TaskGraphSpec(title="race-sched", content="c", task_id="race-sched-1", assignee="member1")]
    )
    assert graph.ok
    orig_start_task = db.task.start_task

    async def interleaving_start(task_id: str, member_name: str, **kwargs):
        assert await db.member.update_member_status(
            "member1", "test_team", MemberStatus.SHUTDOWN_REQUESTED.value
        )
        return await orig_start_task(task_id, member_name, **kwargs)

    monkeypatch.setattr(db.task, "start_task", interleaving_start)
    start_res = await task_manager.start_task("race-sched-1")
    assert not start_res.ok
    assert MemberStatus.SHUTDOWN_REQUESTED.value in start_res.reason

    after = await task_manager.get("race-sched-1")
    assert after.status == TaskStatus.PENDING.value
    assert after.assignee == "member1"
