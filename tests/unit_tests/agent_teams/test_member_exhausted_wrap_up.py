# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""All-members-exhausted wrap-up trigger (kernel side)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from openjiuwen.agent_teams.agent.coordination.kernel import CoordinationKernel
from openjiuwen.agent_teams.schema.status import TaskStatus
from openjiuwen.agent_teams.schema.team import TeamRole


class _Harness:
    def __init__(self) -> None:
        self.sent: list[object] = []

    async def send(self, text: object) -> None:
        self.sent.append(text)


def _kernel(
        *, exhausted: set[str], members: list[str], tasks: list,
        pending_tasks: list | None = None,
) -> tuple:
    harness = _Harness()

    class _MemberDao:
        async def get_team_members(self, _team_name: str):
            return [SimpleNamespace(member_name=name) for name in members]

    class _TaskDao:
        async def get_team_tasks(self, _team_name: str, status: str | None = None):
            return list(pending_tasks or [])

    class _TaskManager:
        async def list_tasks(self):
            return tasks

    backend = SimpleNamespace(
        team_name="t1",
        db=SimpleNamespace(member=_MemberDao(), task=_TaskDao()),
        task_manager=_TaskManager(),
    )
    host = SimpleNamespace(
        role=TeamRole.LEADER,
        member_name="leader",
        infra=SimpleNamespace(team_backend=backend),
        resources=SimpleNamespace(harness=harness),
        has_pending_interrupt=lambda: False,
    )
    kernel = CoordinationKernel(host)
    kernel._lifecycle_state = "running"
    kernel._round_exhausted_members = set(exhausted)
    return kernel, harness


class _Rail:
    def __init__(self) -> None:
        self.armed = False

    def mark_member_exhausted_endgame(self) -> None:
        self.armed = True


@pytest.mark.asyncio
async def test_background_tasks_are_cancelled_and_refs_cleared():
    """roster 刷新 / 收尾检查协程都有强引用，并在边界处 cancel 回收。"""
    kernel, _ = _kernel(exhausted=set(), members=[], tasks=[])

    async def _sleep_forever() -> None:
        await asyncio.sleep(3600)

    refresh = asyncio.create_task(_sleep_forever())
    kernel._team_context_refresh_task = refresh
    kernel._cancel_team_context_refresh_task()
    assert kernel._team_context_refresh_task is None

    wrap_up = asyncio.create_task(_sleep_forever())
    kernel._member_exhausted_wrap_up_task = wrap_up
    kernel._cancel_member_exhausted_wrap_up_task()
    assert kernel._member_exhausted_wrap_up_task is None

    await asyncio.sleep(0)
    assert refresh.cancelled()
    assert wrap_up.cancelled()


@pytest.mark.asyncio
async def test_all_members_exhausted_with_unassigned_pending_triggers_wrap_up():
    task = SimpleNamespace(
        task_id="t-1",
        status=TaskStatus.PENDING.value,
        assignee=None,
    )
    kernel, harness = _kernel(
        exhausted={"m1", "m2"}, members=["m1", "m2"], tasks=[task],
    )
    rail = _Rail()
    kernel._leader_rails = [rail]

    await kernel._evaluate_member_exhausted_wrap_up()

    assert rail.armed is True
    assert kernel._member_exhausted_wrap_up_triggered is True
    assert len(harness.sent) == 1
    assert 'kind="member-exhausted-wrap-up"' in str(harness.sent[0])
    assert "t-1" in str(harness.sent[0])


@pytest.mark.asyncio
async def test_wrap_up_not_triggered_when_a_member_is_available():
    task = SimpleNamespace(
        task_id="t-1",
        status=TaskStatus.PENDING.value,
        assignee=None,
    )
    kernel, harness = _kernel(
        exhausted={"m1"}, members=["m1", "m2"], tasks=[task],
    )
    rail = _Rail()
    kernel._leader_rails = [rail]

    await kernel._evaluate_member_exhausted_wrap_up()

    assert rail.armed is False
    assert harness.sent == []


@pytest.mark.asyncio
async def test_blocked_task_with_exhausted_assignee_counts_as_unowned():
    """scheduled/blocked 任务保留死 assignee，也要算作无人可推进。"""
    task = SimpleNamespace(
        task_id="t-1",
        status=TaskStatus.BLOCKED.value,
        assignee="m1",
    )
    kernel, harness = _kernel(
        exhausted={"m1"}, members=["m1"], tasks=[task],
    )
    rail = _Rail()
    kernel._leader_rails = [rail]

    await kernel._evaluate_member_exhausted_wrap_up()

    assert rail.armed is True
    assert len(harness.sent) == 1
    assert "t-1" in str(harness.sent[0])


@pytest.mark.asyncio
async def test_mark_member_exhausted_schedules_the_check_on_the_leader():
    """收尾检查必须在 leader kernel 上调度。

    ``on_member_exhausted`` 跑在成员 kernel（role != LEADER），在那里调度
    会被角色闸挡掉。
    """
    task = SimpleNamespace(
        task_id="t-1",
        status=TaskStatus.PENDING.value,
        assignee=None,
    )
    kernel, harness = _kernel(
        exhausted=set(), members=["m1"], tasks=[task],
    )
    rail = _Rail()
    kernel._leader_rails = [rail]

    kernel.mark_member_exhausted("m1")
    for _ in range(10):
        await asyncio.sleep(0.01)
        if kernel._member_exhausted_wrap_up_triggered:
            break

    assert rail.armed is True
    assert kernel._member_exhausted_wrap_up_triggered is True
    assert len(harness.sent) == 1
    # 收尾轮注入后接管提示定时器被撤掉，不再唤醒 leader 重派。
    assert kernel._takeover_nudge_task is None
    kernel._cancel_takeover_nudge()


@pytest.mark.asyncio
async def test_promote_armed_takeover_nudge_fires_immediately():
    """空闲 leader 的 stale-pending 可把待触发的接管提示提前注入。"""
    task = SimpleNamespace(task_id="t-1", assignee=None)
    kernel, harness = _kernel(
        exhausted=set(), members=["m1"], tasks=[task], pending_tasks=[task],
    )
    kernel._arm_takeover_nudge("m1")
    assert kernel.has_pending_takeover_nudge() is True

    assert await kernel.promote_member_exhausted_takeover() is True

    assert kernel.has_pending_takeover_nudge() is False
    assert len(harness.sent) == 1
    assert "接管提示" in str(harness.sent[0])


@pytest.mark.asyncio
async def test_promote_without_armed_nudge_is_noop():
    """没有在途接管提示时不注入、不报错，由调用方回退。"""
    kernel, harness = _kernel(
        exhausted=set(), members=["m1"], tasks=[],
    )

    assert kernel.has_pending_takeover_nudge() is False
    assert await kernel.promote_member_exhausted_takeover() is False
    assert harness.sent == []


@pytest.mark.asyncio
async def test_wrap_up_not_triggered_without_unfinished_tasks():
    task = SimpleNamespace(
        task_id="t-1",
        status=TaskStatus.COMPLETED.value,
        assignee="m1",
    )
    kernel, harness = _kernel(
        exhausted={"m1"}, members=["m1"], tasks=[task],
    )
    rail = _Rail()
    kernel._leader_rails = [rail]

    await kernel._evaluate_member_exhausted_wrap_up()

    assert rail.armed is False
    assert harness.sent == []
