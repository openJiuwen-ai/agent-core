# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Read-side resources and call-scope bindings for the team Ops namespace.

This local 0.1.16 backport intentionally contains only the read-only query
surface.  Team event/build scopes are outside the selected migration scope.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Iterator, Protocol

from openjiuwen.agent_teams.monitor.models import MemberInfo, MessageInfo, TaskInfo, TeamInfo

_CURRENT_TEAM: ContextVar[str | None] = ContextVar("team_ops_current_team", default=None)


@dataclass(frozen=True, slots=True)
class MessagePage:
    """One page of team messages as returned by ``ops.team.messages``."""

    items: tuple[MessageInfo, ...]
    next_cursor: str | None


@dataclass(frozen=True, slots=True)
class TaskDependencyInfo:
    """One direct task dependency as exposed through the team Ops namespace."""

    task_id: str
    depends_on_task_id: str
    resolved: bool


@dataclass(frozen=True, slots=True)
class TeamSummary:
    """One team's overview row as returned by ``ops.team.list``."""

    team_name: str
    display_name: str | None
    leader_member_name: str | None
    created: int | None
    updated_at: int | None
    member_count: int


class TeamReadView(Protocol):
    """Read-only query surface over one accessible team."""

    @property
    def hide_dm(self) -> bool:
        """Whether direct (non-broadcast) messages are hidden for this caller."""
        ...

    async def team_info(self) -> TeamInfo | None:
        """Return the team's info, or None if the team row is gone."""
        ...

    async def members(self, status: str | None = None) -> list[MemberInfo]:
        """Return the member roster, optionally filtered by status."""
        ...

    async def member(self, member_name: str) -> MemberInfo | None:
        """Return one member, or None if not found in this team."""
        ...

    async def tasks(self, status: str | None = None) -> list[TaskInfo]:
        """Return the team's tasks, optionally filtered by status."""
        ...

    async def task(self, task_id: str) -> TaskInfo | None:
        """Return one task, or None if not found."""
        ...

    async def task_dependencies(self, task_id: str) -> list[TaskDependencyInfo]:
        """Return the task's direct dependencies."""
        ...

    async def messages(self) -> list[MessageInfo]:
        """Return the team's messages (the caller filters and paginates)."""
        ...

    async def message(self, message_id: str) -> MessageInfo | None:
        """Return one message, or None if not found."""
        ...


class TeamResourceResolver(Protocol):
    """Resolve a read view for one team."""

    async def resolve(self, session_id: str | None, team_name: str) -> TeamReadView | None:
        """Return the team's read view, or None when no team row exists."""
        ...

    async def list_teams(self) -> list[TeamSummary]:
        """Return one overview row per team, oldest first."""
        ...


@contextmanager
def bind_team_scope(team_name: str | None) -> Iterator[str | None]:
    """Bind the current team for one call scope."""
    token = _CURRENT_TEAM.set(team_name)
    try:
        yield team_name
    finally:
        _CURRENT_TEAM.reset(token)


def current_team_name() -> str | None:
    """Return the team bound to the current call, if any."""
    return _CURRENT_TEAM.get()


__all__ = [
    "MessagePage",
    "TaskDependencyInfo",
    "TeamReadView",
    "TeamResourceResolver",
    "TeamSummary",
    "bind_team_scope",
    "current_team_name",
]
