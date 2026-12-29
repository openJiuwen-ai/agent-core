# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
"""DeepAgent event-handler implementation.

Routes core EventQueue events through the TaskScheduler
pipeline and updates TaskPlan state accordingly.
"""
from __future__ import annotations

import asyncio
import uuid
from contextlib import suppress
from typing import TYPE_CHECKING, Any, Dict, Optional

import anyio

from openjiuwen.core.common.logging import logger
from openjiuwen.core.controller.modules.event_handler import (
    EventHandler,
    EventHandlerInput,
)
from openjiuwen.core.controller.schema.event import (
    InputEvent,
    TaskInteractionEvent,
)
from openjiuwen.core.controller.schema.task import (
    Task as CoreTask,
)
from openjiuwen.core.controller.schema.task import (
    TaskStatus as CoreTaskStatus,
)
from openjiuwen.harness.task_loop.loop_queues import (
    LoopQueues,
)
from openjiuwen.harness.task_loop.task_loop_event_executor import (
    DEEP_TASK_TYPE,
)
from openjiuwen.harness.tools import SESSION_SPAWN_TASK_TYPE

if TYPE_CHECKING:
    from opentelemetry.trace import Span

    from openjiuwen.harness.deep_agent import (
        DeepAgent,
    )


_CANCEL_WAIT_TIMEOUT = 1.5


def _error_result(error: str, output: Optional[str] = None) -> Dict[str, Any]:
    """Build an error result that survives the answer-stream adapter."""
    return {
        "output": output or error,
        "result_type": "error",
        "error": error,
    }


class TaskLoopEventHandler(EventHandler):
    """EventHandler that drives the outer task loop.

    Creates core Tasks via TaskManager so that the
    TaskScheduler can pick them up and dispatch to
    TaskLoopEventExecutor.

    Uses a per-round Future pattern: each iteration of
    the outer loop creates a new asyncio.Future via
    prepare_round(), and completion/failed/abort events
    resolve that Future. A monotonic round_id prevents
    stale completions from resolving the wrong Future.

    Attributes:
        _deep_agent: Back-reference to the owning
            DeepAgent instance.
        _last_result: Result of the most recent
            iteration (used by the outer loop).
        _current_future: The Future for the current
            round, created by prepare_round().
        _round_id: Monotonic counter for correlation.
    """

    def __init__(
        self, deep_agent: "DeepAgent"
    ) -> None:
        super().__init__()
        self._deep_agent = deep_agent
        self._last_result: Optional[
            Dict[str, Any]
        ] = None
        # Per-round Future + monotonic round_id
        self._current_future: Optional[
            asyncio.Future
        ] = None
        self._round_id: int = 0
        self._round_request: tuple[Span | None, str, str] | None = None
        self._round_task_ids: Dict[int, str] = {}
        self._interaction_queues: Optional[
            LoopQueues
        ] = None
        self._session_toolkit = None

    @property
    def last_result(
        self,
    ) -> Optional[Dict[str, Any]]:
        """Result from the last handle_input call."""
        return self._last_result

    @property
    def interaction_queues(
        self,
    ) -> Optional[LoopQueues]:
        """Interaction queues for steer/follow_up."""
        return self._interaction_queues

    @interaction_queues.setter
    def interaction_queues(
        self,
        queues: Optional[LoopQueues],
    ) -> None:
        """Set interaction queues used by task-loop."""
        self._interaction_queues = queues

    def set_session_toolkit(self, toolkit) -> None:
        """Inject SessionToolkit for async spawn tracking."""
        self._session_toolkit = toolkit

    def prepare_round(self) -> int:
        """Create a new Future for this round.

        Must be called before publishing the input event.
        Any previous unresolved Future is cancelled.

        Returns:
            The round_id for correlation.
        """
        from openjiuwen.extensions.observability.span_context import get_bound_root_context

        if (
            self._current_future is not None
            and not self._current_future.done()
        ):
            self._current_future.cancel()
        self._round_id += 1
        self._current_future = asyncio.Future()
        # Keep the bound root context local to the one active round. Only its
        # existing round ID crosses the event queue and task storage.
        self._round_request = get_bound_root_context()
        return self._round_id

    def request_for_round(
        self, round_id: int | None
    ) -> tuple[Span | None, str, str] | None:
        """Never lend a new request to a late task from a cancelled round."""
        if round_id != self._round_id or self._current_future is None or self._current_future.done():
            return None
        return self._round_request

    async def wait_completion(
        self,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Await the current round's Future.

        Args:
            timeout: Max seconds to wait.
                None means no limit.

        Returns:
            Result dict. On timeout, cancels the scheduler task for this round
            and returns a standard error result.
        """
        if self._current_future is None:
            return {"error": "no active round"}
        round_id = self._round_id
        scope = None
        try:
            if timeout is not None:
                with anyio.fail_after(timeout) as scope:
                    result = await self._current_future
            else:
                result = await self._current_future
        except TimeoutError as error:
            if scope is None or not scope.cancel_called:
                raise error
            await self._cancel_timed_out_round(round_id)
            result = _error_result(
                "completion_timeout",
                output=(
                    "Task loop round timed out after "
                    f"{timeout:g} seconds."
                ),
            )
        except asyncio.CancelledError:
            result = {"error": "cancelled"}
            self._last_result = result
            raise
        finally:
            self._round_task_ids.pop(round_id, None)
            if round_id == self._round_id:
                self._round_request = None
        if not result:
            result = {"status": "completed"}
        self._last_result = result
        return result

    async def _cancel_timed_out_round(self, round_id: int) -> None:
        """Cancel the scheduler task associated with a timed-out round."""
        coordinator = self._deep_agent.loop_coordinator
        if coordinator is not None:
            coordinator.request_abort()
        task_id = self._round_task_ids.get(round_id)
        if task_id is None:
            logger.warning(
                "Task loop round %s timed out before its task was registered",
                round_id,
            )
            return
        if self.task_scheduler is None:
            logger.warning(
                "Cannot cancel timed-out task %s: task scheduler is unavailable",
                task_id,
            )
            return
        cancel_task = asyncio.create_task(
            self.task_scheduler.cancel_task(task_id),
            name=f"task-loop-timeout-cancel[{task_id}]",
        )
        try:
            cancelled = await asyncio.wait_for(
                asyncio.shield(cancel_task),
                timeout=_CANCEL_WAIT_TIMEOUT,
            )
        except TimeoutError:
            logger.warning(
                "Cancelling timed-out task %s for round %s exceeded %.1f seconds",
                task_id,
                round_id,
                _CANCEL_WAIT_TIMEOUT,
            )
            cancel_task.add_done_callback(
                self._consume_cancel_task_result
            )
            return
        except Exception:
            logger.exception(
                "Failed to cancel timed-out task %s for round %s",
                task_id,
                round_id,
            )
            return
        if not cancelled:
            logger.warning(
                "Task scheduler did not cancel timed-out task %s for round %s",
                task_id,
                round_id,
            )

    @staticmethod
    def _consume_cancel_task_result(task: asyncio.Task) -> None:
        """Retrieve a late cancellation result to avoid an orphaned error."""
        with suppress(asyncio.CancelledError, Exception):
            task.result()

    def _resolve_future(
        self,
        result: Dict[str, Any],
        round_id: int,
    ) -> None:
        """Resolve the current round's Future.

        Only resolves if round_id matches the current
        _round_id. This prevents a stale completion
        from accidentally resolving the next round's
        Future.

        Args:
            result: Result dict to set.
            round_id: The round this result belongs to.
        """
        if round_id != self._round_id:
            logger.warning(
                f"Stale resolve: round_id={round_id} "
                f"!= current={self._round_id}, "
                f"discarding result"
            )
            return
        if (
            self._current_future is not None
            and not self._current_future.done()
        ):
            self._current_future.set_result(result)

    async def handle_input(
        self,
        inputs: EventHandlerInput,
    ) -> Optional[Dict]:
        """Create a core Task for scheduling.

        Does NOT await completion — the outer loop uses
        prepare_round() + wait_completion() instead.
        All error paths resolve the current Future so
        the caller never hangs.

        Args:
            inputs: Contains the InputEvent and Session.

        Returns:
            Ack dict with status and task_id.
        """
        agent = self._deep_agent
        event = inputs.event
        session = inputs.session

        # Cancellation can precede task registration. Never resubmit an ended round.
        current_round = (event.metadata or {}).get("_handler_round_id")
        if current_round is None:
            current_round = self._round_id
        elif current_round != self._round_id or (
            self._current_future is not None and self._current_future.done()
        ):
            return {"status": "stale_round_skipped"}

        # Extract query from InputEvent
        query = self._extract_query(event)
        task_id = (
            event.metadata.get("task_id")
            if event.metadata
            else None
        )
        run_kind = (
            event.metadata.get("run_kind", None)
            if event.metadata
            else None
        )

        run_context = (
            event.metadata.get("run_context", None)
            if event.metadata
            else None
        )

        # Set by NativeHarness.resume: continue the paused round's preserved
        # context instead of appending a new user turn.
        resume_continuation = (
            event.metadata.get("_resume_continuation", False)
            if event.metadata
            else False
        )

        coordinator = agent.loop_coordinator
        if coordinator is None:
            logger.warning(
                "handle_input called without "
                "LoopCoordinator"
            )
            self._resolve_future(
                _error_result("no LoopCoordinator"),
                current_round,
            )
            return {"status": "failed"}

        # Resolve task_id from TaskPlan if available
        # (skip for follow_up — use random UUID)
        is_follow_up = (
            event.metadata.get("is_follow_up")
            if event.metadata
            else False
        )
        if (
            not task_id
            and not is_follow_up
            and session is not None
        ):
            state = agent.load_state(session)
            if state.task_plan is not None:
                next_task = (
                    state.task_plan.get_next_task()
                )
                if next_task is not None:
                    task_id = next_task.id

        # Fallback to random UUID
        if not task_id:
            task_id = uuid.uuid4().hex

        session_id = (
            session.get_session_id()
            if session
            else "default"
        )

        # Write round_id into metadata BEFORE add_task
        # (add_task does model_copy, so post-add writes
        # would be lost).
        task_metadata = {
            "_handler_round_id": current_round,
            "run_kind": run_kind,
            "run_context": run_context,
            "is_follow_up": is_follow_up,
            "_resume_continuation": resume_continuation,
        }

        try:
            core_task = CoreTask(
                session_id=session_id,
                task_id=task_id,
                task_type=DEEP_TASK_TYPE,
                description=query,
                status=CoreTaskStatus.SUBMITTED,
                metadata=task_metadata,
                inputs=[event] if isinstance(event, InputEvent) else None,
            )
            if self._task_manager is not None:
                await self._task_manager.add_task(
                    core_task
                )
            else:
                self._resolve_future(
                    _error_result("task_manager is None"),
                    current_round,
                )
                return {"status": "failed"}
        except Exception as e:
            logger.error(
                f"handle_input failed: {e}"
            )
            self._resolve_future(
                _error_result(str(e)), current_round,
            )
            return {
                "status": "failed",
                "error": str(e),
            }

        # Success — do NOT resolve here; wait for
        # completion/failed callback to resolve.
        self._round_task_ids[current_round] = task_id
        return {
            "status": "submitted",
            "task_id": task_id,
        }

    async def handle_task_interaction(
        self,
        inputs: EventHandlerInput,
    ) -> Optional[Dict]:
        """Handle an interrupt result or a steer event.

        Interrupt results resolve the current round so the outer loop can
        surface the interaction to its caller. Text interactions remain
        steering messages for the running inner agent.

        Args:
            inputs: Contains TaskInteractionEvent.

        Returns:
            Acknowledgement dict.
        """
        event = inputs.event
        msg = ""
        if isinstance(event, TaskInteractionEvent):
            round_id = (
                event.metadata.get(
                    "_handler_round_id", self._round_id
                )
                if event.metadata
                else self._round_id
            )
            task_id = (
                event.metadata.get("task_id")
                if event.metadata
                else None
            )
            if event.interaction:
                first = event.interaction[0]
                data = getattr(first, "data", None)
                if (
                    isinstance(data, dict)
                    and data.get("result_type") == "interrupt"
                ):
                    self._resolve_future(data, round_id)
                    return {
                        "status": "input_required",
                        "task_id": task_id,
                    }
                msg = getattr(
                    first, "text", str(first)
                )
        if msg and self.interaction_queues is not None:
            self.interaction_queues.push_steer(msg)
        logger.info(f"Steer injected: {msg[:100]}")
        return {
            "status": "steer_injected",
            "msg": msg,
        }

    async def handle_task_completion(
        self,
        inputs: EventHandlerInput,
    ) -> Optional[Dict]:
        """Signal completion to the outer loop.

        Resolves the per-round Future so that
        wait_completion() returns the result.

        Args:
            inputs: Contains TaskCompletionEvent.

        Returns:
            Acknowledgement dict.
        """
        event = inputs.event
        task_type = (
            event.metadata.get("task_type")
            if event.metadata
            else None
        )
        task_id = (
            event.metadata.get("task_id")
            if event.metadata
            else None
        )

        if task_type == SESSION_SPAWN_TASK_TYPE:
            await self._complete_session_spawn(task_id, inputs, is_error=False)
            return {"status": "session_spawn_completed", "task_id": task_id}

        round_id = (
            event.metadata.get(
                "_handler_round_id", self._round_id
            )
            if event.metadata
            else self._round_id
        )

        # Extract result from task_result data
        result: Dict[str, Any] = {}
        task_result = getattr(
            event, "task_result", None
        )
        if task_result:
            for df in task_result:
                data = getattr(df, "data", None)
                if isinstance(data, dict):
                    result = data
                    break
                text = getattr(df, "text", None)
                if text:
                    result["output"] = text

        self._resolve_future(result, round_id)

        return {
            "status": "completed",
            "task_id": task_id,
        }

    async def handle_task_failed(
        self,
        inputs: EventHandlerInput,
    ) -> Optional[Dict]:
        """Signal failure to the outer loop.

        Resolves the per-round Future with an error
        dict so that wait_completion() returns it.

        Args:
            inputs: Contains TaskFailedEvent.

        Returns:
            Acknowledgement dict.
        """
        event = inputs.event
        task_type = (
            event.metadata.get("task_type")
            if event.metadata
            else None
        )
        task_id = (
            event.metadata.get("task_id")
            if event.metadata
            else None
        )

        error_msg = getattr(
            event, "error_message", "unknown"
        )

        if task_type == SESSION_SPAWN_TASK_TYPE:
            await self._complete_session_spawn(task_id, inputs, is_error=True)
            return {"status": "session_spawn_failed", "task_id": task_id, "error": str(error_msg)}

        round_id = (
            event.metadata.get(
                "_handler_round_id", self._round_id
            )
            if event.metadata
            else self._round_id
        )

        failure = {"error": str(error_msg)}
        if event.metadata and "error_details" in event.metadata:
            failure["error_details"] = event.metadata["error_details"]
        if event.metadata and event.metadata.get("code"):
            failure["code"] = event.metadata["code"]
        self._resolve_future(failure, round_id)
        return {"status": "failed", "task_id": task_id, **failure}

    async def handle_follow_up(
        self,
        inputs: EventHandlerInput,
    ) -> Optional[Dict]:
        """Handle a follow-up event.

        Pushes the follow-up message into the
        interaction_queues.follow_up buffer so the
        outer task loop can pick it up after the
        current iteration completes.

        Args:
            inputs: Contains FollowUpEvent.

        Returns:
            Acknowledgement dict (must be non-empty
            to avoid MessageQueue ValueError).
        """
        event = inputs.event
        msg = ""
        if hasattr(event, "input_data"):
            for df in event.input_data:
                text = getattr(df, "text", None)
                if text:
                    msg = str(text)
                    break
        if msg and self.interaction_queues is not None:
            self.interaction_queues.push_follow_up(
                msg
            )
        logger.info(
            f"Follow-up queued: {msg[:100]}"
        )
        return {
            "status": "follow_up_queued",
            "msg": msg,
        }

    @staticmethod
    def _extract_query(event: Any) -> str:
        """Pull the round's query text from an InputEvent.

        Several text frames mean several inputs queued up together and drive
        one round; they join here so the task description is the whole batch.
        The unjoined frames stay on the event, which rides along on the task —
        that is what lets the inner loop hand rails the individual inputs.
        """
        if isinstance(event, InputEvent):
            texts = [str(getattr(df, "text", "")) for df in event.input_data]
            texts = [text for text in texts if text]
            if texts:
                return "\n".join(texts)
            for df in event.input_data:
                data = getattr(df, "data", None)
                if isinstance(data, dict):
                    return str(
                        data.get("query", data)
                    )
        return ""

    async def _complete_session_spawn(
        self, task_id: str, inputs: EventHandlerInput, is_error: bool
    ) -> None:
        """Handle SESSION_SPAWN completion/failure.

        Routes based on whether parent agent has active invoke:
        - Active invoke: push_steer (data)
        - No active invoke: schedule delayed auto-invoke

        Args:
            task_id: Task identifier.
            inputs: Event handler input.
            is_error: Whether task failed.
        """
        result_str = ""
        error_str = ""
        if is_error:
            error_str = self._extract_error_from_event(inputs)
        else:
            result_str = self._extract_result_from_event(inputs)

        # Update SessionToolkit
        if self._session_toolkit is not None:
            if is_error:
                self._session_toolkit.mark_failed(task_id, error_str)
            else:
                self._session_toolkit.mark_completed(task_id, result_str)

        task_description = (
            inputs.event.metadata.get("task_description")
            if inputs.event.metadata
            else ""
        )
        agent = self._deep_agent
        language = agent.deep_config.language if agent.deep_config else "cn"
        steer_text = self._format_session_spawn_steer(
            task_description, is_error, result_str, error_str, language
        )

        if agent.is_invoke_active:
            # Path 1: Active invoke - steer
            if self.interaction_queues is not None:
                self.interaction_queues.push_steer(steer_text)
            logger.info(
                f"[SessionSpawn] task_id={task_id} completed, "
                "steer pushed (active invoke)"
            )
        else:
            # Path 2: No active invoke - schedule auto-invoke
            if not agent.is_auto_invoke_scheduled:
                from openjiuwen.extensions.observability.span_context import bind_root_span_context

                agent.set_auto_invoke_scheduled(True)
                # An internal wakeup has no submitting user request.
                with bind_root_span_context(None, session_id="", request_id=""):
                    asyncio.create_task(agent.schedule_auto_invoke_on_spawn_done(steer_text))
            logger.info(
                f"[SessionSpawn] task_id={task_id} completed, "
                "auto-invoke scheduled"
            )

    @staticmethod
    def _extract_result_from_event(inputs: EventHandlerInput) -> str:
        """Extract result from completion event."""
        event = inputs.event
        task_result = getattr(event, "task_result", None)
        if task_result:
            for df in task_result:
                data = getattr(df, "data", None)
                if isinstance(data, dict):
                    output = data.get("output", "")
                    return str(output)[:500]
                text = getattr(df, "text", None)
                if text:
                    return str(text)[:500]
        return ""

    @staticmethod
    def _extract_error_from_event(inputs: EventHandlerInput) -> str:
        """Extract error from failure event."""
        event = inputs.event
        error_msg = getattr(event, "error_message", "unknown")
        return str(error_msg)[:300]

    @staticmethod
    def _format_session_spawn_steer(
        task_description: str, is_error: bool, result: str, error: str, language: str
    ) -> str:
        """Format steer text for session spawn completion."""
        templates = {
            "cn": {
                "error": "[后台任务失败] 任务描述={task_description}, 错误={detail}",
                "success": "[后台任务完成] 任务描述={task_description}, 结果={detail}"
            },
            "en": {
                "error": "[Background task failed] Task Description={task_description}, Error={detail}",
                "success": "[Background task completed] Task Description={task_description}, Result={detail}"
            }
        }
        
        lang_templates = templates.get(language, templates["cn"])
        
        template = lang_templates["error"] if is_error else lang_templates["success"]
        detail = error if is_error else result
        
        return template.format(task_description=task_description, detail=detail)

    async def on_abort(self) -> None:
        """Signal abort to the outer loop.

        Resolves the current round's Future with an
        error dict so wait_completion() returns
        immediately.
        """
        self._resolve_future(
            {"error": "aborted"}, self._round_id,
        )


__all__ = [
    "TaskLoopEventHandler",
]
