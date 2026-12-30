# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Goal capability and the sole writer of persistent ``GoalRecord`` state."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from typing import Any, Awaitable, Callable, Optional, Protocol

from openjiuwen.harness.goal.schema import (
    GoalAssessment,
    GoalAssessmentStatus,
    GoalOperationError,
    GoalRecord,
    GoalStatus,
    GoalStopConfig,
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


def snapshot_goal(record: GoalRecord, configured_limit: int | None) -> dict[str, Any]:
    """Project the effective limit for a live or persisted Goal record."""
    limit = record.effective_attempt_limit(configured_limit)
    snapshot = {**record.to_dict(), "effective_max_attempts": limit}
    if record.status is GoalStatus.BLOCKED and limit is not None and record.attempt_count >= limit:
        snapshot["last_stop_reason"] = "attempt_limit_exhausted"
    return snapshot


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
        language: str = "cn",
    ) -> None:
        self._store = store
        self._event_manager = event_manager
        self._control_lock = control_lock
        self._has_output_stream = has_output_stream
        self._cancel_active_round = cancel_active_round
        self._emit_event = emit_event
        self._notify_work = notify_work
        self.stop_config: GoalStopConfig | None = None
        self.language = language

    @property
    def configured_attempt_limit(self) -> int | None:
        """Return the attempt limit from the shared stop policy."""
        return self.stop_config.max_attempts if self.stop_config is not None else None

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
                in_flight = self._has_in_flight_goal_attempt(record)
                if not in_flight and self._attempt_limit_reached(record):
                    return record.copy_for_response()
                await self._resume_locked(record, in_flight=in_flight)
            return record.copy_for_response()

    async def extend_attempts_and_resume(
        self,
        *,
        goal_id: str,
        expected_revision: int,
        additional_attempts: int,
    ) -> GoalRecord:
        """Grant a finite number of attempts to the same exhausted goal."""
        if type(additional_attempts) is not int or additional_attempts < 1:
            raise GoalOperationError(
                operation="extend", code="invalid_attempts", message="additional_attempts must be a positive integer",
            )
        async with self._control_lock:
            record = self._store.load()
            if record is None or record.goal_id != goal_id or record.revision != expected_revision:
                raise GoalOperationError(
                    operation="extend", code="stale_goal", message="Goal changed before extension", goal=record,
                )
            limit = record.effective_attempt_limit(self.configured_attempt_limit)
            if record.status is not GoalStatus.BLOCKED or limit is None or record.attempt_count < limit:
                raise GoalOperationError(
                    operation="extend", code="invalid_state", message="Goal attempt limit has not been exhausted",
                    goal=record,
                )
            # Historical records can already be over their limit. Grant exactly
            # the number of additional attempts the user asked for.
            record.extended_attempt_limit = record.attempt_count + additional_attempts
            record.last_stop_reason = None
            await self._resume_locked(record, in_flight=False)
            return record.copy_for_response()

    async def _resume_locked(self, record: GoalRecord, *, in_flight: bool) -> None:
        # Settle an open clock even if pause hid that segment from the UI.
        record.settle_active_time(keep_active=False)
        record.status = GoalStatus.ACTIVE
        record.start_timing()
        # Preserve an in-flight attempt's generation so its assessment can commit.
        record.touch(bump_revision=not in_flight)
        self._store.save(record)
        await self._commit_store_locked()
        if self._has_output_stream():
            if not in_flight:
                self._ensure_goal_work_locked(record)
            self._emit_goal_updated_locked(record)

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

    async def ensure_active_goal_work_locked(self) -> bool:
        """Queue work for the active goal or settle its exhausted idle record.

        The caller must hold the shared interaction control lock and must already
        have acquired an output stream.
        """
        record = self._store.load()
        if record is None or record.status is not GoalStatus.ACTIVE:
            return False
        if self._attempt_limit_reached(record):
            if not self._has_in_flight_goal_attempt(record):
                await self._block_exhausted_goal_locked(record)
            return False
        return self._ensure_goal_work_locked(record)

    async def _block_exhausted_goal_locked(self, record: GoalRecord) -> None:
        """Persist attempt exhaustion before notifying the host."""
        record.settle_active_time(keep_active=False)
        record.status = GoalStatus.BLOCKED
        record.last_stop_reason = "attempt_limit_exhausted"
        record.touch()
        self._event_manager.discard_goal_work(session_id=record.session_id, goal_id=record.goal_id)
        self._store.save(record)
        await self._commit_store_locked()
        if self._has_output_stream():
            self._emit_goal_updated_locked(record)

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
            if self._attempt_limit_reached(record):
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
            if assessment.status is not GoalAssessmentStatus.COMPLETE and self._attempt_limit_reached(record):
                assessment = replace(
                    assessment,
                    status=GoalAssessmentStatus.BLOCKED,
                    stop_reason="attempt_limit_exhausted",
                )
            record.last_assessment = assessment
            if assessment.status is GoalAssessmentStatus.COMPLETE:
                record.settle_active_time(keep_active=False)
                record.status = GoalStatus.COMPLETED
                record.last_stop_reason = "completed"
            elif assessment.status is GoalAssessmentStatus.BLOCKED:
                record.settle_active_time(keep_active=False)
                record.status = GoalStatus.BLOCKED
                record.last_stop_reason = assessment.stop_reason or "blocked"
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
        if self._attempt_limit_reached(record):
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
        self._emit_event(InteractionEvent.goal_updated(self.snapshot(record)))

    def snapshot(self, record: GoalRecord) -> dict[str, Any]:
        """Project the effective limit without changing the persisted base limit."""
        return snapshot_goal(record, self.configured_attempt_limit)

    def is_attempt_limit_blocked(self, record: GoalRecord) -> bool:
        """Recognize both current and older blocked records at their limit."""
        return record.status is GoalStatus.BLOCKED and self._attempt_limit_reached(record)

    def _attempt_limit_reached(self, record: GoalRecord) -> bool:
        limit = record.effective_attempt_limit(self.configured_attempt_limit)
        return limit is not None and record.attempt_count >= limit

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
