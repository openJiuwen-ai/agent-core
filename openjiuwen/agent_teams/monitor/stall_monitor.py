# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Deterministic non-LLM global stall watchdog and budget ledger.

Complements process-local :class:`StaleTaskHandler` by inspecting a whole-team
roster keyed by :class:`~openjiuwen.agent_teams.schema.status.MemberStatus` and
diagnosing deadlocks only when every member is in
:data:`~openjiuwen.agent_teams.schema.status.MEMBER_QUIESCENT_STATUSES`
(never interrupting active workers in ``STARTING``/``BUSY``/``RESTARTING``/
``SHUTDOWN_REQUESTED``).

Integrates with :class:`~openjiuwen.agent_teams.tools.database.board_dao.BoardDao`
via :meth:`GlobalStallMonitor.evaluate_board` to detect unread results left on
the shared board when the coordinator is parked.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from openjiuwen.agent_teams.schema.status import (
    MEMBER_QUIESCENT_STATUSES,
    MemberStatus,
)

if TYPE_CHECKING:
    from openjiuwen.agent_teams.tools.database.board_dao import BoardDao

StallReason = Literal[
    "ok",
    "active_workers",
    "crashed_with_tasks",
    "cyclic_wait",
    "dangling_wait",
    "unanswered_mention",
    "unaddressed_result",
]

_WAITING_STATUSES: frozenset[MemberStatus] = frozenset(
    {
        MemberStatus.READY,
        MemberStatus.PAUSED,
        MemberStatus.DORMANT,
    }
)

_UNAVAILABLE_WAIT_TARGET_STATUSES: frozenset[MemberStatus] = frozenset(
    {
        MemberStatus.ERROR,
        MemberStatus.STOPPED,
        MemberStatus.SHUTDOWN,
    }
)


@dataclass
class MemberSnapshot:
    """Point-in-time liveness and board-cursor state for a team member."""

    name: str
    status: MemberStatus
    last_read_seq: int = 0
    open_tasks: int = 0
    waiting_on: str | None = None
    unanswered_mention_age_s: float = 0.0


@dataclass(frozen=True)
class StallDiagnosis:
    """Structured output of :meth:`GlobalStallMonitor.evaluate`."""

    stalled: bool
    reason: StallReason
    target_member: str | None = None
    detail: str = ""


class GlobalStallMonitor:
    """Cross-member deadlock detector aligned with :class:`MemberStatus`.

    Evaluation order (only when every member is quiescent, i.e. in
    :data:`MEMBER_QUIESCENT_STATUSES`):
    1. ``crashed_with_tasks``: a member is in ``MemberStatus.ERROR`` while
       still owning open tasks.
    2. ``cyclic_wait``: two or more waiting members form a wait cycle
       (``A -> B -> ... -> A``).
    3. ``dangling_wait``: a waiting member waits on a target that is absent
       from the roster or in ``ERROR``/``STOPPED``/``SHUTDOWN``.
    4. ``unanswered_mention``: a waiting member has an unanswered ``@mention``
       older than ``mention_timeout_s``.
    5. ``unaddressed_result``: ``board_head_seq > coordinator.last_read_seq``
       while the coordinator is parked waiting.
    """

    def __init__(
        self,
        *,
        mention_timeout_s: float = 30.0,
        coordinator_name: str = "coordinator",
    ) -> None:
        if mention_timeout_s < 0:
            raise ValueError("mention_timeout_s must be non-negative")
        self.mention_timeout_s = float(mention_timeout_s)
        self.coordinator_name = str(coordinator_name or "coordinator")

    def evaluate(
        self,
        roster: list[MemberSnapshot],
        *,
        board_head_seq: int,
    ) -> StallDiagnosis:
        """Inspect the team roster and return a deterministic stall diagnosis."""
        if any(m.status not in MEMBER_QUIESCENT_STATUSES for m in roster):
            return StallDiagnosis(
                stalled=False,
                reason="active_workers",
                detail="At least one member is actively running",
            )

        for member in roster:
            if member.status == MemberStatus.ERROR and member.open_tasks > 0:
                return StallDiagnosis(
                    stalled=True,
                    reason="crashed_with_tasks",
                    target_member=self.coordinator_name,
                    detail=(
                        f"Member '{member.name}' is in ERROR state "
                        f"with {member.open_tasks} open task(s)"
                    ),
                )

        wait_graph = {
            m.name: m.waiting_on
            for m in roster
            if m.status in _WAITING_STATUSES and m.waiting_on
        }
        for start in wait_graph:
            visited: set[str] = set()
            curr: str | None = start
            while curr and curr in wait_graph:
                if curr in visited:
                    return StallDiagnosis(
                        stalled=True,
                        reason="cyclic_wait",
                        target_member=self.coordinator_name,
                        detail=f"Cyclic wait detected involving '{curr}'",
                    )
                visited.add(curr)
                curr = wait_graph[curr]

        statuses = {m.name: m.status for m in roster}
        for member in roster:
            target = member.waiting_on
            if member.status in _WAITING_STATUSES and target:
                target_status = statuses.get(target)
                if target_status is None or target_status in _UNAVAILABLE_WAIT_TARGET_STATUSES:
                    status_label = target_status.value if target_status is not None else "absent"
                    return StallDiagnosis(
                        stalled=True,
                        reason="dangling_wait",
                        target_member=self.coordinator_name,
                        detail=f"Member '{member.name}' waits on '{target}' ({status_label})",
                    )

        for member in roster:
            if (
                member.status in _WAITING_STATUSES
                and member.unanswered_mention_age_s > 0.0
                and member.unanswered_mention_age_s >= self.mention_timeout_s
            ):
                return StallDiagnosis(
                    stalled=True,
                    reason="unanswered_mention",
                    target_member=member.name,
                    detail=(
                        f"Member '{member.name}' has an unanswered mention "
                        f"({member.unanswered_mention_age_s:.1f}s >= {self.mention_timeout_s:.1f}s)"
                    ),
                )

        for member in roster:
            if (
                member.name == self.coordinator_name
                and member.status in _WAITING_STATUSES
                and int(board_head_seq) > int(member.last_read_seq)
            ):
                return StallDiagnosis(
                    stalled=True,
                    reason="unaddressed_result",
                    target_member=self.coordinator_name,
                    detail=(
                        f"Board head #{board_head_seq} > "
                        f"{self.coordinator_name} last_read_seq #{member.last_read_seq}"
                    ),
                )

        return StallDiagnosis(stalled=False, reason="ok", detail="Team settled cleanly")

    def evaluate_board(
        self,
        roster: list[MemberSnapshot],
        *,
        board_dao: BoardDao,
    ) -> StallDiagnosis:
        """Evaluate ``roster`` using live ``head_seq`` and member cursors from ``board_dao``."""
        hydrated: list[MemberSnapshot] = []
        for member in roster:
            cursor_seq = board_dao.get_cursor(member.name)
            hydrated.append(
                MemberSnapshot(
                    name=member.name,
                    status=member.status,
                    last_read_seq=max(int(member.last_read_seq), int(cursor_seq)),
                    open_tasks=member.open_tasks,
                    waiting_on=member.waiting_on,
                    unanswered_mention_age_s=member.unanswered_mention_age_s,
                )
            )
        return self.evaluate(hydrated, board_head_seq=board_dao.head_seq())


@dataclass
class StallBudgetLedger:
    """Thread-safe hard budget guard for token, request, and wall-clock limits.

    Named distinctly from ``openjiuwen.core.workflow.engine.budget.BudgetLedger``
    and keeps its internal lock out of dataclass fields so ``asdict()``,
    ``deepcopy()``, and equality comparisons work cleanly.
    """

    max_tokens: int = 100_000
    max_requests: int = 20
    max_wall_seconds: float = 300.0
    tokens_used: int = 0
    requests_used: int = 0
    started_at: float = field(default_factory=time.monotonic)

    def __post_init__(self) -> None:
        self._lock = threading.Lock()

    def __deepcopy__(self, memo: dict) -> StallBudgetLedger:
        with self._lock:
            cloned = StallBudgetLedger(
                max_tokens=self.max_tokens,
                max_requests=self.max_requests,
                max_wall_seconds=self.max_wall_seconds,
                tokens_used=self.tokens_used,
                requests_used=self.requests_used,
                started_at=self.started_at,
            )
        memo[id(self)] = cloned
        return cloned

    def record(self, *, tokens: int = 0, requests: int = 1) -> None:
        """Atomically record consumed tokens and LLM/tool requests."""
        with self._lock:
            self.tokens_used += max(0, int(tokens))
            self.requests_used += max(0, int(requests))

    def exceeded_reason(self, *, now: float | None = None) -> str | None:
        """Return a human-readable reason if any hard ceiling is exceeded."""
        with self._lock:
            if self.tokens_used > self.max_tokens:
                return f"token_budget_exceeded ({self.tokens_used}>{self.max_tokens})"
            if self.requests_used > self.max_requests:
                return f"request_budget_exceeded ({self.requests_used}>{self.max_requests})"
            current = time.monotonic() if now is None else float(now)
            elapsed = current - self.started_at
            if elapsed > self.max_wall_seconds:
                return f"wall_timeout_exceeded ({elapsed:.1f}s>{self.max_wall_seconds:.1f}s)"
            return None

    def can_continue(self, *, now: float | None = None) -> bool:
        """Return ``True`` while all budget dimensions remain within bounds."""
        return self.exceeded_reason(now=now) is None


__all__ = [
    "GlobalStallMonitor",
    "MemberSnapshot",
    "StallBudgetLedger",
    "StallDiagnosis",
    "StallReason",
]
