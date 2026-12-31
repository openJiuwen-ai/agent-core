# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Goal capability and the sole writer of persistent ``GoalRecord`` state."""
from __future__ import annotations

import asyncio
import logging
from contextlib import AbstractAsyncContextManager, nullcontext
from typing import Awaitable, Callable, Optional, Protocol

from openjiuwen.harness.goal.schema import (
    GoalAssessment,
    GoalAssessmentStatus,
    GoalOperationError,
    GoalRecord,
    GoalStatus,
)
from openjiuwen.harness.prompts import resolve_language
from openjiuwen.harness.schema.interaction import InteractionEvent, RoundWorkItem
from openjiuwen.harness.task_loop.event_manager import EventManager

logger = logging.getLogger(__name__)


CancelRound = Callable[..., Awaitable[None]]


class GoalStore(Protocol):
    """Persistence surface required by GoalManager."""

    @property
    def session_id(self) -> str:
        ...

    def load(self) -> Optional[GoalRecord]:
        ...

    def save(self, record: GoalRecord) -> None:
        ...

    def clear(self) -> None:
        ...

    async def commit(self) -> None:
        ...


class GoalManager:
    """Session-scoped Goal capability.

    All writes share the interaction control lock with output attachment and
    work scheduling.  The manager never sees WebSocket/request objects.
    """

    def __init__(
        self,
        *,
        store: GoalStore,
        event_manager: EventManager,
        control_lock: asyncio.Lock,
        has_output_stream: Callable[[], bool],
        cancel_active_round: CancelRound,
        emit_event: Callable[[InteractionEvent], None],
        notify_work: Callable[[], None],
        resume_output: Callable[[], AbstractAsyncContextManager[bool]] | None = None,
        language: str = "cn",
    ) -> None:
        self._store = store
        self._event_manager = event_manager
        self._control_lock = control_lock
        self._has_output_stream = has_output_stream
        self._resume_output = resume_output
        self._cancel_active_round = cancel_active_round
        self._emit_event = emit_event
        self._notify_work = notify_work
        self.language = language

    @property
    def language(self) -> str:
        return self._language

    @language.setter
    def language(self, value: str) -> None:
        self._language = resolve_language(value)

    def get_store(self, session_id: str | None = None) -> GoalStore:
        """Expose the session store for read-only tools and rails only."""
        if session_id is not None and session_id != self._store.session_id:
            raise ValueError("GoalManager is bound to a different session")
        return self._store

    def peek(self) -> Optional[GoalRecord]:
        """Return a deep-copied GoalRecord without waiting on the control lock.

        Hosts may use this for display/routing heuristics (for example deciding
        whether an attempt-boundary ``chat.final`` is intermediate). Prefer
        ``await get()`` when a lock-consistent snapshot is required.
        """
        record = self._store.load()
        return record.copy_for_response() if record is not None else None

    async def get(self) -> Optional[GoalRecord]:
        async with self._control_lock:
            record = self._store.load()
            return record.copy_for_response() if record is not None else None

    async def set(
        self,
        objective: str,
        *,
        overwrite_confirmed: bool = False,
        token_budget: Optional[int] = None,
        max_attempts: Optional[int] = None,
    ) -> GoalRecord:
        normalized = objective.strip()
        if not normalized:
            raise GoalOperationError(
                operation="set",
                code="invalid_objective",
                message="goal objective must not be empty",
            )
        if token_budget is not None and token_budget <= 0:
            raise GoalOperationError(
                operation="set",
                code="invalid_objective",
                message="token_budget must be positive",
            )
        if max_attempts is not None and max_attempts <= 0:
            raise GoalOperationError(
                operation="set",
                code="invalid_objective",
                message="max_attempts must be positive",
            )

        async with self._control_lock:
            existing = self._store.load()
            if existing is not None and not overwrite_confirmed:
                raise GoalOperationError(
                    operation="set",
                    code="already_exists",
                    message="a goal already exists for this session",
                    goal=existing,
                )

            if existing is not None:
                self._event_manager.discard_goal_work(
                    session_id=existing.session_id,
                    goal_id=existing.goal_id,
                )

            record = GoalRecord.create(
                session_id=self._store.session_id,
                objective=normalized,
                token_budget=token_budget,
                max_attempts=max_attempts,
            )
            self._store.save(record)
            await self._commit_store_locked()

            # An existing stream remains the one and only consumer.  Queue the
            # replacement work before aborting the old goal round so the stream
            # naturally continues into the replacement.
            if self._has_output_stream():
                self._ensure_goal_work_locked(record)
                self._emit_goal_updated_locked(record)

            if existing is not None:
                await self._cancel_active_round(
                    expected_run_kind="goal",
                    expected_goal_id=existing.goal_id,
                    reason="goal_overwrite",
                )

            return record.copy_for_response()

    async def pause(self) -> Optional[GoalRecord]:
        async with self._control_lock:
            record = self._store.load()
            if record is None:
                return None
            if record.status is GoalStatus.ACTIVE:
                # Do not bump revision: the in-flight goal round is allowed to
                # finish naturally (including assessment).  Bumping would make
                # the finishing attempt look stale and drop last_assessment /
                # COMPLETE.  Pending continuations are discarded below.
                self._event_manager.discard_goal_work(
                    session_id=record.session_id,
                    goal_id=record.goal_id,
                )
                # Always settle first so hosts that only display time_used while
                # paused (and ignore active_started_at) do not jump to 0.
                record.settle_active_time(keep_active=False)
                # If an attempt is still finishing, reopen the clock for
                # backend accounting. Resume's start_timing is a no-op while
                # this remains set; CONTINUE under PAUSED settles it closed.
                if self._has_in_flight_goal_attempt(record):
                    record.start_timing()
                record.status = GoalStatus.PAUSED
                record.touch(bump_revision=False)
                self._store.save(record)
                await self._commit_store_locked()
                if self._has_output_stream():
                    self._emit_goal_updated_locked(record)
            return record.copy_for_response()

    async def resume(self) -> Optional[GoalRecord]:
        async with self._control_lock:
            record = self._store.load()
            if record is None:
                return None
            if record.status in (GoalStatus.PAUSED, GoalStatus.BLOCKED):
                # While paused, hosts freeze on time_used_seconds. If an attempt
                # kept running, active_started_at still tracks that segment—
                # fold it into time_used here so becoming ACTIVE jumps the
                # displayed total. Idle pause (no open clock) is a no-op.
                in_flight = self._has_in_flight_goal_attempt(record)
                record.settle_active_time(keep_active=False)
                record.status = GoalStatus.ACTIVE
                record.start_timing()
                # Idle / BLOCKED resume bumps revision and may ensure a new
                # attempt (generation token). If the same attempt is still
                # running, keep the revision so its assessment can commit and
                # do not queue a duplicate round.
                record.touch(bump_revision=not in_flight)
                self._store.save(record)
                # Pin just the reused reader during persistence. Shutdown may
                # still close it, so check availability again before scheduling.
                output = self._resume_output() if self._resume_output is not None else nullcontext(True)
                async with output as ready:
                    await self._commit_store_locked()
                if ready and self._has_output_stream():
                    if not in_flight:
                        self._ensure_goal_work_locked(record)
                    self._emit_goal_updated_locked(record)
            return record.copy_for_response()

    async def clear(self) -> Optional[GoalRecord]:
        async with self._control_lock:
            record = self._store.load()
            if record is None:
                return None
            record.settle_active_time(keep_active=False)
            self._store.clear()
            await self._commit_store_locked()
            self._event_manager.discard_goal_work(
                session_id=record.session_id,
                goal_id=record.goal_id,
            )
            await self._cancel_active_round(
                expected_run_kind="goal",
                expected_goal_id=record.goal_id,
                reason="goal_clear",
            )
            if self._has_output_stream():
                self._emit_event(InteractionEvent.goal_updated(None))
            return record.copy_for_response()

    def ensure_active_goal_work_locked(self) -> bool:
        """Ensure the current ACTIVE record has one queued/dequeued/active work.

        The caller must hold the shared interaction control lock and must already
        have acquired an output stream.
        """
        record = self._store.load()
        if record is None or record.status is not GoalStatus.ACTIVE:
            return False
        return self._ensure_goal_work_locked(record)

    async def begin_attempt(
        self,
        *,
        goal_id: str,
        revision: int,
    ) -> Optional[GoalRecord]:
        """Validate and record the start of one goal attempt."""
        async with self._control_lock:
            record = self._store.load()
            if record is None or not self._matches_active(record, goal_id, revision):
                return None
            record.attempt_count += 1
            record.start_timing()
            record.touch()
            self._store.save(record)
            await self._commit_store_locked()
            return record.copy_for_response()

    async def accumulate_usage(
        self,
        *,
        goal_id: str,
        revision: int,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cached_input_tokens: int = 0,
    ) -> None:
        async with self._control_lock:
            record = self._store.load()
            if record is None or not self._matches_in_flight(record, goal_id, revision):
                return
            # PAUSED finishing attempts still own active_started_at; flush them too.
            if record.active_started_at is not None and record.status in (
                GoalStatus.ACTIVE,
                GoalStatus.PAUSED,
            ):
                record.settle_active_time(keep_active=True)
            record.token_usage.accumulate(input_tokens, output_tokens, cached_input_tokens)
            record.touch()
            self._store.save(record)
            await self._commit_store_locked()

    async def apply_assessment(
        self,
        *,
        goal_id: str,
        revision: int,
        assessment: GoalAssessment,
    ) -> Optional[GoalRecord]:
        """Commit an assessment only when its goal generation is still current.

        Accepts ACTIVE or PAUSED records with the same ``goal_id``/``revision``.
        Pause stops *continuation* but lets the current attempt finish: CONTINUE
        keeps PAUSED (no new work), while COMPLETE/BLOCKED override PAUSED.
        """
        async with self._control_lock:
            record = self._store.load()
            if record is None or not self._matches_in_flight(record, goal_id, revision):
                return None
            record.last_assessment = assessment
            if assessment.status is GoalAssessmentStatus.COMPLETE:
                record.settle_active_time(keep_active=False)
                record.status = GoalStatus.COMPLETED
                record.last_stop_reason = "completed"
            elif assessment.status is GoalAssessmentStatus.BLOCKED:
                record.settle_active_time(keep_active=False)
                record.status = GoalStatus.BLOCKED
                record.last_stop_reason = "blocked"
            elif record.status is GoalStatus.ACTIVE:
                record.settle_active_time(keep_active=True)
            elif record.status is GoalStatus.PAUSED:
                # Attempt finished under pause: stop the clock; resume opens a
                # fresh segment so idle pause time is not counted.
                record.settle_active_time(keep_active=False)
            record.touch()
            self._store.save(record)
            await self._commit_store_locked()

            if record.status is GoalStatus.ACTIVE and self._has_output_stream():
                self._ensure_goal_work_locked(record)
            if self._has_output_stream():
                self._emit_goal_updated_locked(record)
            return record.copy_for_response()

    def _ensure_goal_work_locked(self, record: GoalRecord) -> bool:
        if record.status is not GoalStatus.ACTIVE or not self._has_output_stream():
            return False
        from openjiuwen.harness.prompts.sections.goal import build_goal_task_query

        work = RoundWorkItem.goal(
            inputs={"query": build_goal_task_query(record, self._language)},
            goal_id=record.goal_id,
            revision=record.revision,
            session_id=record.session_id,
        )
        queued = self._event_manager.push_goal(work)
        if queued:
            self._notify_work()
        return queued

    def _emit_goal_updated_locked(self, record: GoalRecord) -> None:
        self._emit_event(InteractionEvent.goal_updated(record.to_dict()))

    async def _commit_store_locked(self) -> None:
        commit = getattr(self._store, "commit", None)
        if callable(commit):
            await commit()

    @staticmethod
    def _matches_active(
        record: Optional[GoalRecord],
        goal_id: str,
        revision: int,
    ) -> bool:
        return (
            record is not None
            and record.status is GoalStatus.ACTIVE
            and record.goal_id == goal_id
            and record.revision == revision
        )

    def _has_in_flight_goal_attempt(self, record: GoalRecord) -> bool:
        """Whether a dequeued/active goal attempt is still executing.

        Call after ``discard_goal_work`` so queued continuations are ignored.
        Match by ``goal_id`` only: the finishing attempt must stay visible to
        pause/resume even if revision was bumped.
        """
        return self._event_manager.has_running_goal(goal_id=record.goal_id)

    @staticmethod
    def _matches_in_flight(
        record: Optional[GoalRecord],
        goal_id: str,
        revision: int,
    ) -> bool:
        """Whether an in-flight attempt may still write usage/assessment.

        PAUSED is included so ``/goal pause`` can let the current round finish
        naturally without discarding its assessment.
        """
        return (
            record is not None
            and record.status in (GoalStatus.ACTIVE, GoalStatus.PAUSED)
            and record.goal_id == goal_id
            and record.revision == revision
        )


__all__ = ["GoalManager", "GoalStore"]
