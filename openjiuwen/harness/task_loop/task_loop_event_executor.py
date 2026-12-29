# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
"""DeepAgent task-executor implementation.

Wraps inner ReActAgent execution as a TaskExecutor
so it can be driven by the core TaskScheduler.
"""
from __future__ import annotations

from typing import (
    Any,
    AsyncIterator,
    Callable,
    Dict,
    Tuple,
    TYPE_CHECKING,
)

from openjiuwen.core.common.logging import logger
from openjiuwen.core.common.security.user_config import UserConfig
from openjiuwen.core.common.timing_log import emit_timing
from openjiuwen.core.controller.modules.task_scheduler import (
    TaskExecutor,
    TaskExecutorDependencies,
)
from openjiuwen.core.controller.schema.controller_output import (
    ControllerOutputChunk,
    ControllerOutputPayload,
)
from openjiuwen.core.controller.schema.dataframe import (
    JsonDataFrame,
    TextDataFrame,
)
from openjiuwen.core.controller.schema.event import (
    EventType,
    InputEvent,
)
from openjiuwen.core.foundation.llm.model_error_normalizer import model_error_code_from_exception
from openjiuwen.core.foundation.llm.timeout import get_timeout_details
from openjiuwen.core.session.agent import Session
from openjiuwen.core.single_agent.rail.base import (
    AgentCallbackContext,
    AgentCallbackEvent,
    TaskIterationInputs,
)

if TYPE_CHECKING:
    from openjiuwen.core.controller.schema.task import Task
    from openjiuwen.harness.deep_agent import (
        DeepAgent,
    )

DEEP_TASK_TYPE = "deep_agent_task"


class TaskLoopEventExecutor(TaskExecutor):
    """TaskExecutor that delegates to the inner ReActAgent.

    Attributes:
        _deep_agent: Back-reference to the owning
            DeepAgent instance.
    """

    def __init__(
        self,
        dependencies: TaskExecutorDependencies,
        deep_agent: "DeepAgent",
    ) -> None:
        super().__init__(dependencies)
        self._deep_agent = deep_agent

    async def execute_ability(
        self,
        task_id: str,
        session: Session,
    ) -> AsyncIterator[ControllerOutputChunk]:
        """Execute a task via the inner ReActAgent.

        Args:
            task_id: Task identifier (core Task.task_id).
            session: Current session.

        Yields:
            ControllerOutputChunk for each output.
        """
        from openjiuwen.extensions.observability.span_context import bind_root_span_context

        agent = self._deep_agent
        if agent.react_agent is None:
            logger.warning(
                "execute_ability called without "
                "react_agent"
            )
            return

        tasks = await self._task_manager.get_task(
            task_filter=self._make_filter(task_id)
        )
        round_id = (tasks[0].metadata or {}).get("_handler_round_id") if tasks else None
        handler = agent.event_handler
        root_context = handler.request_for_round(round_id) if handler is not None else None
        root, root_session_id, request_id = (
            root_context if root_context is not None else (None, "", "")
        )
        # Restore the scheduler's context before yielding control to the consumer.
        with bind_root_span_context(root, session_id=root_session_id, request_id=request_id):
            chunk = await self._execute_iteration(task_id, session, tasks)
        yield chunk

    async def _execute_iteration(
        self, task_id: str, session: Session, tasks: list[Task],
    ) -> ControllerOutputChunk:
        agent = self._deep_agent
        query: Any = task_id
        raw_input: Any = None
        input_parts: list[str] | None = None

        if tasks:
            core_task = tasks[0]
            desc = core_task.description
            if desc:
                query = desc

            if core_task.inputs:
                for evt in core_task.inputs:
                    if isinstance(evt, InputEvent):
                        raw_input = self._extract_interactive_input(evt)
                        input_parts = self._extract_input_parts(evt)
                        if raw_input is not None:
                            break

        state = self._get_state(session)
        plan_task = self._get_plan_task(state, task_id)
        if plan_task:
            query = (
                f"{plan_task.content}: {plan_task.description}"
                if plan_task.description
                else plan_task.content
            )

        cid = session.get_session_id()

        # Read is_follow_up / run_kind / run_context from task metadata
        # written by the handler.
        is_follow_up = False
        task_run_kind = None
        task_run_context = None
        if tasks:
            meta = tasks[0].metadata or {}
            is_follow_up = bool(meta.get("is_follow_up", False))
            task_run_kind = meta.get("run_kind")
            task_run_context = meta.get("run_context")

        coordinator = agent.loop_coordinator
        iteration = (
            (coordinator.current_iteration + 1)
            if coordinator
            else 1
        )

        query_preview = str(query)[:120]
        if UserConfig.is_sensitive():
            logger.info(
                f"[OuterLoop] iteration={iteration} "
                f"task_id={task_id}"
            )
        else:
            logger.info(
                f"[OuterLoop] iteration={iteration} "
                f"task_id={task_id}, "
                f"query={query_preview}"
            )

        # Build iteration context for lifecycle.
        # Rails may modify iter_inputs.query in
        # before_task_iteration (e.g. task_instruction template).
        loop_event = InputEvent.from_user_input(query)
        iter_inputs = TaskIterationInputs(
            iteration=iteration,
            loop_event=loop_event,
            conversation_id=cid,
            query=query,
            is_follow_up=is_follow_up,
            run_kind=task_run_kind,
            run_context=task_run_context,
        )
        ctx = AgentCallbackContext(
            agent=agent,
            inputs=iter_inputs,
            session=session,
        )

        # Mark task in-progress in TaskPlan
        if self._get_plan_task(state, task_id):
            state.task_plan.mark_in_progress(task_id)

        # Fire BEFORE_TASK_ITERATION.
        # Rails may modify iter_inputs.query here.
        emit_timing("task_iteration_start", ctx=ctx, session_id=cid, task_id=task_id, task_iteration=iteration)
        await ctx.fire(
            AgentCallbackEvent.BEFORE_TASK_ITERATION
        )

        # Use raw_input (InteractiveInput) if present, otherwise use query.
        effective_query = raw_input or iter_inputs.query or query
        effective: Dict[str, Any] = {
            "query": effective_query,
        }
        # Only when a rail did not rewrite the query out from under them: the
        # parts describe the original batch, so a replaced query wins.
        if input_parts is not None and iter_inputs.query == query:
            effective["_input_parts"] = input_parts
        if cid:
            effective["conversation_id"] = cid
        if tasks and tasks[0].metadata:
            metadata = tasks[0].metadata
            if metadata.get("run_kind") is not None:
                effective["run_kind"] = metadata.get("run_kind")
            if metadata.get("run_context") is not None:
                effective["run_context"] = metadata.get("run_context")
            # Continuation round (NativeHarness.resume): the inner loop must not
            # append a new user turn — it resumes the preserved context.
            if metadata.get("_resume_continuation"):
                effective["_resume_continuation"] = True

        # Pass steering queue reference so the inner
        # ReAct loop can drain it before each model call.
        handler = agent.event_handler
        steering_window = None
        if handler is not None:
            queues = getattr(
                handler, "interaction_queues", None
            )
            if queues is not None:
                effective["_steering_queue"] = queues.steering
                steering_inbox = getattr(agent, "_steering_inbox", None)
                if steering_inbox is not None:
                    steering_window = steering_inbox.bind(queues.steering)

        # Tracks whether AFTER_TASK_ITERATION fired on the success path so the
        # error path can fire it exactly once. Round-boundary cleanup rails
        # (snapshot, otel span close, ...) must run even when the round fails.
        after_fired = False
        try:
            try:
                result = await agent.react_agent.invoke(
                    effective, session, _streaming=True
                )
            finally:
                if steering_window is not None:
                    steering_window.finish()
            is_interrupt = result.get("result_type") == "interrupt"

            # Mark completed in TaskPlan (skip for interrupt)
            if not is_interrupt:
                if self._get_plan_task(state, task_id):
                    summary = str(result.get("output", ""))[:200]
                    state.task_plan.mark_completed(task_id, summary)

            # Fire AFTER_TASK_ITERATION. Set the guard *before* firing so a
            # callback raising here does not make the except branch fire the
            # event a second time — it stays strictly once per round.
            iter_inputs.result = result
            ctx.inputs = iter_inputs
            after_fired = True
            await ctx.fire(
                AgentCallbackEvent
                .AFTER_TASK_ITERATION
            )
            emit_timing("task_iteration_end", ctx=ctx, session_id=cid, task_id=task_id, task_iteration=iteration)

            if is_interrupt and tasks:
                core_task = tasks[0]
                core_task.input_required_fields = {
                    "interrupt_ids": result.get("interrupt_ids", []),
                }
                await self._task_manager.update_task(core_task)

            # increment_iteration is called in
            # DeepAgent._run_task_loop after yield.

            outcome = "interrupted" if is_interrupt else "completed"
            if UserConfig.is_sensitive():
                logger.info(
                    f"[OuterLoop] iteration={iteration} "
                    f"task_id={task_id} {outcome}"
                )
            else:
                logger.info(
                    f"[OuterLoop] iteration={iteration} "
                    f"task_id={task_id} {outcome}, "
                    f"output="
                    f"{str(result.get('output', ''))[:200]}"
                )

            payload = ControllerOutputPayload(
                type=(
                    EventType.TASK_INTERACTION
                    if is_interrupt
                    else EventType.TASK_COMPLETION
                ),
                data=[JsonDataFrame(data=result)],
                metadata={"task_id": task_id},
            )
            return ControllerOutputChunk(
                index=0,
                payload=payload,
                last_chunk=True,
            )
        except Exception as exc:
            err_text = str(exc).strip() or type(exc).__name__
            logger.error(
                f"Task {task_id} execution failed: "
                f"{err_text}",
                exc_info=True,
            )

            # Mark failed in TaskPlan
            if self._get_plan_task(state, task_id):
                state.task_plan.mark_cancelled(task_id, err_text)

            error_code = model_error_code_from_exception(exc)
            # Fire AFTER_TASK_ITERATION on the failure path too, so per-round
            # cleanup rails run symmetrically with the success path. Carry an
            # error-shaped result and the exception; a callback failing here
            # must not mask the original task error, so swallow + log it.
            if not after_fired:
                iter_inputs.result = {
                    "result_type": "error",
                    "error": err_text,
                }
                if error_code:
                    iter_inputs.result["code"] = error_code
                ctx.inputs = iter_inputs
                ctx.exception = exc
                try:
                    await ctx.fire(
                        AgentCallbackEvent
                        .AFTER_TASK_ITERATION
                    )
                    emit_timing(
                        "task_iteration_end", ctx=ctx, session_id=cid, task_id=task_id, task_iteration=iteration,
                    )
                except Exception:
                    logger.error(
                        "AFTER_TASK_ITERATION callback failed on the "
                        "error path for task %s",
                        task_id,
                        exc_info=True,
                    )

            metadata = {"task_id": task_id}
            if error_code:
                metadata["code"] = error_code
            details = get_timeout_details(exc)
            if details is not None:
                metadata["error_details"] = details
            payload = ControllerOutputPayload(
                type=EventType.TASK_FAILED,
                data=[TextDataFrame(text=err_text)],
                metadata=metadata,
            )
            return ControllerOutputChunk(
                index=0,
                payload=payload,
                last_chunk=True,
            )

    async def can_pause(
        self,
        task_id: str,
        session: Session,
    ) -> Tuple[bool, str]:
        """Pause is not supported."""
        _ = task_id
        _ = session
        return False, "pause not supported"

    async def pause(
        self,
        task_id: str,
        session: Session,
    ) -> bool:
        """Pause is not supported."""
        _ = task_id
        _ = session
        return False

    async def can_cancel(
        self,
        task_id: str,
        session: Session,
    ) -> Tuple[bool, str]:
        """Cancellation is always allowed."""
        _ = task_id
        _ = session
        return True, ""

    async def cancel(
        self,
        task_id: str,
        session: Session,
    ) -> bool:
        """Cancel a task by marking it FAILED.

        Args:
            task_id: Task to cancel.
            session: Current session.

        Returns:
            True if cancellation succeeded.
        """
        state = self._get_state(session)
        if self._get_plan_task(state, task_id):
            state.task_plan.mark_cancelled(task_id, "cancelled")
        coordinator = self._deep_agent.loop_coordinator
        if coordinator:
            coordinator.request_abort()
        return True

    def _get_state(self, session: Session) -> Any:
        """Load DeepAgentState from session."""
        return self._deep_agent.load_state(session)

    def _get_plan_task(self, state: Any, task_id: str) -> Any:
        """Return the TaskPlan item for task_id, or None."""
        if state and state.task_plan:
            return state.task_plan.get_task(task_id)
        return None

    @staticmethod
    def _make_filter(task_id: str) -> Any:
        """Build a TaskFilter for a single task_id."""
        from openjiuwen.core.controller.modules.task_manager import (
            TaskFilter,
        )
        return TaskFilter(task_id=task_id)

    @staticmethod
    def _extract_interactive_input(event: Any) -> Any:
        """Extract InteractiveInput from InputEvent if present."""
        from openjiuwen.core.session import InteractiveInput

        if not isinstance(event, InputEvent):
            return None
        for df in event.input_data:
            data = getattr(df, "data", None)
            if isinstance(data, dict):
                query = data.get("query")
                if isinstance(query, InteractiveInput):
                    return query
        return None

    @staticmethod
    def _extract_input_parts(event: Any) -> list[str] | None:
        """Return the round's inputs unjoined, when there is more than one.

        Inputs that queued up together drive one round and reach the model as
        one message, but the inner loop hands them to ON_USER_MESSAGE rails as
        a list first — a rail can then drop a whole input that a later one
        supersedes instead of parsing a joined body. One input needs no list;
        the inner loop derives it from the query itself.
        """
        if not isinstance(event, InputEvent):
            return None
        texts = [str(getattr(df, "text", "")) for df in event.input_data]
        texts = [text for text in texts if text]
        return texts if len(texts) > 1 else None


def build_deep_executor(
    deep_agent: "DeepAgent",
) -> Callable[
    [TaskExecutorDependencies],
    "TaskLoopEventExecutor",
]:
    """Create a builder factory for registry.

    Args:
        deep_agent: The owning DeepAgent instance.

    Returns:
        A callable that accepts dependencies and
        returns a TaskLoopEventExecutor.
    """
    def _builder(
        deps: TaskExecutorDependencies,
    ) -> TaskLoopEventExecutor:
        return TaskLoopEventExecutor(
            deps, deep_agent
        )
    return _builder


__all__ = [
    "DEEP_TASK_TYPE",
    "TaskLoopEventExecutor",
    "build_deep_executor",
]
