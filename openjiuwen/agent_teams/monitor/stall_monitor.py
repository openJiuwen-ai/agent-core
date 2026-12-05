# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Deterministic non-LLM global swarm stall watchdog and hard budget ledger.

Complements process-local :class:`StaleTaskHandler` by inspecting the whole
team roster at once and diagnosing deadlocks only when zero live members are
``running`` (never interrupting active builds or long-running tool calls).
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Literal

MemberState = Literal["running", "waiting", "crashed", "stopped"]
StallReason = Literal[
    "ok",
    "active_workers",
    "crashed_with_tasks",
    "cyclic_wait",
    "unanswered_mention",
    "unaddressed_result",
]


@dataclass
class MemberSnapshot:
    """Point-in-time liveness and cursor state for a team member."""

    name: str
    state: MemberState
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
    """Cross-member deadlock detector that never interrupts active workers.

    Evaluation order (only when zero members have ``state == "running"``):
    1. ``crashed_with_tasks``: a member crashed while still owning open tasks.
    2. ``cyclic_wait``: two or more waiting members form a wait cycle
       (``A -> B -> ... -> A``).
    3. ``unanswered_mention``: a waiting member has an unanswered ``@mention``
       older than ``mention_timeout_s``.
    4. ``unaddressed_result``: ``board_head_seq > coordinator.last_read_seq``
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
        if any(m.state == "running" for m in roster):
            return StallDiagnosis(
                stalled=False,
                reason="active_workers",
                detail="At least one member is actively running",
            )

        for member in roster:
            if member.state == "crashed" and member.open_tasks > 0:
                return StallDiagnosis(
                    stalled=True,
                    reason="crashed_with_tasks",
                    target_member=self.coordinator_name,
                    detail=f"Member '{member.name}' crashed with {member.open_tasks} open task(s)",
                )

        wait_graph = {
            m.name: m.waiting_on
            for m in roster
            if m.state == "waiting" and m.waiting_on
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

        for member in roster:
            if (
                member.state == "waiting"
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
                and member.state == "waiting"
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


@dataclass
class BudgetLedger:
    """Thread-safe hard budget guard for token, request, and wall-clock limits."""

    max_tokens: int = 100_000
    max_requests: int = 20
    max_wall_seconds: float = 300.0
    tokens_used: int = 0
    requests_used: int = 0
    started_at: float = field(default_factory=time.monotonic)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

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
    "BudgetLedger",
    "GlobalStallMonitor",
    "MemberSnapshot",
    "MemberState",
    "StallDiagnosis",
    "StallReason",
]
