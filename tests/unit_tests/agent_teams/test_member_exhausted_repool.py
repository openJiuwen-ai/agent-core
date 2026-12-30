# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Member-exhaustion repool routing differs by dispatch mode."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from openjiuwen.agent_teams.agent.coordination.kernel import CoordinationKernel
from openjiuwen.agent_teams.schema.status import TaskStatus
from openjiuwen.agent_teams.schema.team import TeamRole


class _FakeTaskDao:
    def __init__(self) -> None:
        self.reset: list[str] = []
        self.released: list[tuple[str, str | None]] = []

    async def get_tasks_by_assignee(self, _team_name: str, _member: str):
        return [
            SimpleNamespace(
                task_id="active-1",
                status=TaskStatus.IN_PROGRESS.value,
                assignee="member-1",
            ),
            SimpleNamespace(
                task_id="pending-1",
                status=TaskStatus.PENDING.value,
                assignee="member-1",
            ),
        ]

    async def reset_task(self, task_id: str):
        self.reset.append(task_id)
        return SimpleNamespace(task_id=task_id)

    async def release_pending_assignment(
            self, task_id: str, *, expected_assignee: str | None = None,
    ):
        self.released.append((task_id, expected_assignee))
        return SimpleNamespace(task_id=task_id, assignee=None)


def _kernel(dispatch_mode: str) -> tuple[CoordinationKernel, _FakeTaskDao]:
    dao = _FakeTaskDao()
    host = SimpleNamespace(
        role=TeamRole.TEAMMATE,
        blueprint=SimpleNamespace(
            spec=SimpleNamespace(dispatch_mode=dispatch_mode),
        ),
        infra=SimpleNamespace(
            team_backend=SimpleNamespace(
                team_name="team-1",
                db=SimpleNamespace(task=dao),
            ),
        ),
    )
    return CoordinationKernel(host), dao


@pytest.mark.asyncio
async def test_autonomous_repool_releases_pending_assignment() -> None:
    kernel, dao = _kernel("autonomous")
    repooled = await kernel._repool_member_inflight_tasks(
        "member-1", context="test",
    )
    assert set(repooled) == {"active-1", "pending-1"}
    assert dao.reset == ["active-1"]
    assert dao.released == [("pending-1", "member-1")]


@pytest.mark.asyncio
async def test_scheduled_repool_keeps_queued_pending_assignment() -> None:
    """scheduled 的 PENDING(assignee) 是调度器队列，不能清 assignee。"""
    kernel, dao = _kernel("scheduled")
    repooled = await kernel._repool_member_inflight_tasks(
        "member-1", context="test",
    )
    assert repooled == ["active-1"]
    assert dao.reset == ["active-1"]
    assert dao.released == []
