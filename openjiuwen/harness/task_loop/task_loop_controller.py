# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
"""TaskLoopController — Controller subclass for round-based loops.

Encapsulates round management (prepare/wait/complete),
follow-up queue operations, and loop exit logic that
are specific to the DeepAgent outer task loop.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from openjiuwen.core.common.run_context import RunContext
from openjiuwen.core.controller.base import Controller
from openjiuwen.core.controller.schema.event import InputEvent
from openjiuwen.core.session.agent import Session
from openjiuwen.core.single_agent.rail.base import SteeringInput
from openjiuwen.extensions.observability.semconv import DEFAULT_EXECUTION_SUBJECT_ID
from openjiuwen.extensions.observability.span_context import (
    current_trajectory_execution,
    is_trajectory_execution_active,
    is_trajectory_subject_suppressed,
)
from openjiuwen.harness.task_loop.loop_queues import (
    LoopQueues,
)


class TaskLoopController(Controller):
    """Controller subclass with round-based loop support.

    Encapsulates round management (prepare/wait/complete),
    follow-up queue operations, and loop exit logic that
    are specific to the DeepAgent outer task loop.
    """

    def __init__(self) -> None:
        super().__init__()

    def _get_interaction_queues(
        self,
    ) -> Optional[LoopQueues]:
        """Get interaction queues from DeepAgent handler.

        TaskLoopController is intended to be paired with
        TaskLoopEventHandler, but we keep this defensive
        in case a different handler is configured.
        """
        handler = self._event_handler
        if handler is None:
            return None
        return getattr(handler, "interaction_queues", None)

    async def submit_round(
        self,
        session: Session,
        query: str,
        is_follow_up: bool = False,
        run_kind: Any = None,
        run_context: RunContext | None = None,
        *,
        task_id: Optional[str] = None,
        turn_number: Optional[int] = None,
        resume_continuation: bool = False,
        trajectory_key: tuple[str, str] | None = None,
    ) -> None:
        """Prepare a round, build InputEvent, publish it.

        Encapsulates: handler.prepare_round() + event
        construction + metadata injection + publish.

        Args:
            session: Current session.
            query: User query text.
            is_follow_up: Whether this round is a
                follow-up continuation.
            run_kind: Run kind for heartbeat support.
            run_context: Run context for heartbeat support.
            task_id: Optional caller-supplied task id. When given it is
                injected into the event metadata so the handler uses it as
                the scheduler task id, letting the caller later target it via
                ``task_scheduler.cancel_task``. When None the handler derives
                a task id as before.
            turn_number: 1-based number of the user turn that owns this round.
                It is transported explicitly because the scheduler executes
                the task in a different async context from the submitter.
            resume_continuation: When True this round continues the existing
                conversation context without appending a new user turn (used by
                ``NativeHarness.resume`` to pick a paused round back up in
                place). The flag rides the event metadata down to the inner
                ReAct loop.
            trajectory_key: Trace-owning session and subject for this round.
                Defaults to the runtime session and its default subject.
        """
        handler = self._event_handler
        round_id = handler.prepare_round()

        event = InputEvent.from_user_input(query)
        event.metadata = event.metadata or {}
        event.metadata["_handler_round_id"] = round_id
        from openjiuwen.harness.moa.state import active_moa_input_origin, active_moa_work_binding

        moa_binding = active_moa_work_binding.get()
        if moa_binding is not None:
            event.metadata["_moa_work_binding"] = moa_binding
            event.metadata["_moa_input_origin"] = active_moa_input_origin.get()
        execution = current_trajectory_execution()
        target_key = trajectory_key or (session.get_session_id(), DEFAULT_EXECUTION_SUBJECT_ID)
        suppressed = is_trajectory_subject_suppressed(target_key)
        if trajectory_key is not None or execution is not None or suppressed:
            event.metadata["_trajectory_subject_key"] = list(target_key)
            if suppressed:
                event.metadata["_trajectory_execution_rejected"] = True
            elif execution is not None:
                if execution.key == target_key and is_trajectory_execution_active(execution):
                    event.metadata["_trajectory_execution"] = [*execution.key, execution.token]
                else:
                    event.metadata["_trajectory_execution_rejected"] = True
        if is_follow_up:
            event.metadata["is_follow_up"] = True
        if run_kind is not None:
            event.metadata["run_kind"] = run_kind
        if run_context is not None:
            event.metadata["run_context"] = run_context
        if task_id is not None:
            event.metadata["task_id"] = task_id
        if turn_number is not None:
            event.metadata["_turn_number"] = turn_number
        if resume_continuation:
            event.metadata["_resume_continuation"] = True

        # Register synchronously so the caller cannot start its completion
        # timeout before a scheduler task exists. Keep input submission on the
        # event queue so ordering, error wrapping, and event instrumentation are
        # preserved; completion/failure use the same queue as before.
        await self._event_queue.publish_event(
            self._card.id, session, event
        )

    async def wait_round_completion(
        self,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Wait for the current round to complete.

        Delegates to event_handler.wait_completion().

        Args:
            timeout: Max seconds to wait. None means
                no limit.

        Returns:
            Result dict from the round.
        """
        return await self._event_handler.wait_completion(
            timeout=timeout,
        )

    def drain_follow_up(self) -> List[str]:
        """Drain follow-up messages from handler queues.

        Returns:
            List of follow-up message strings.
        """
        queues = self._get_interaction_queues()
        if queues is not None:
            return queues.drain_follow_up()
        return []

    def drain_steering(self) -> List["str | SteeringInput"]:
        """Drain steering messages left unconsumed in handler queues.

        A steer that landed after the ReAct loop's final queue check has no
        next model call to deliver it. The round-settle path rescues those
        into the follow-up admission so they are not stranded; nothing else
        should read this queue — the inner loop drains it per model call.

        Returns:
            Queued steering inputs, oldest first.
        """
        queues = self._get_interaction_queues()
        if queues is not None:
            return queues.drain_steering()
        return []

    def enqueue_follow_up(self, msg: str, *, source: Optional[str] = None) -> None:
        """Enqueue a follow-up message for the next outer round.

        Rails can use this to request a continuation or confirmation
        round without coupling to the handler's queue implementation.
        """
        queues = self._get_interaction_queues()
        if queues is not None:
            queues.push_follow_up(msg, source=source)

    def consume_follow_up_source(self, msg: str) -> Optional[str]:
        """Consume the optional source tag attached to a queued follow-up message."""
        queues = self._get_interaction_queues()
        if queues is not None and hasattr(queues, "consume_follow_up_source"):
            return queues.consume_follow_up_source(msg)
        return None

    def enqueue_steer(self, msg: str) -> None:
        """Push a steering message into the current round's steering queue.

        The inner ReAct loop drains this queue before each model call,
        allowing real-time guidance without interrupting the current round.
        Used when a user sends a message while a goal round is running.
        """
        queues = self._get_interaction_queues()
        if queues is not None:
            queues.push_steer(msg)

    def has_follow_up(self) -> bool:
        """Check if follow-up messages are pending.

        Returns:
            True if there are pending follow-up messages.
        """
        queues = self._get_interaction_queues()
        if queues is not None:
            return queues.has_follow_up()
        return False


__all__ = ["TaskLoopController"]
