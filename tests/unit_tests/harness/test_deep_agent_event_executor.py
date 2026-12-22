# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
"""Unit tests for TaskLoopEventExecutor."""
# pylint: disable=protected-access
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace
from unittest.mock import AsyncMock

from typing import Any, Dict, List, Optional, Tuple

import pytest
from opentelemetry.sdk.trace import TracerProvider

from openjiuwen.core.controller.config import (
    ControllerConfig,
)
from openjiuwen.core.controller.modules.event_queue import (
    EventQueue,
)
from openjiuwen.core.controller.modules.task_manager import (
    TaskManager,
)
from openjiuwen.core.controller.modules.task_scheduler import (
    TaskExecutorDependencies,
)
from openjiuwen.core.controller.schema.event import (
    EventType,
)
from openjiuwen.core.controller.schema.task import (
    Task as CoreTask,
    TaskStatus as CoreTaskStatus,
)
from openjiuwen.core.context_engine import (
    ContextEngine,
)
from openjiuwen.core.single_agent.rail.base import (
    AgentCallbackEvent,
)
from openjiuwen.core.single_agent.schema.agent_card import (
    AgentCard,
)
from openjiuwen.core.controller.schema.controller_output import ControllerOutputChunk
from openjiuwen.extensions.observability.semconv import GEN_AI_CONVERSATION_ID, OJ_EXECUTION_SUBJECT_ID
from openjiuwen.extensions.observability.span_context import (
    advance_context_window,
    begin_trajectory_execution,
    bind_root_span_context,
    current_trajectory_execution,
    finish_trajectory_execution,
    standalone_trajectory_execution,
    trajectory_producer,
)
from openjiuwen.harness.deep_agent import (
    DeepAgent,
)
from openjiuwen.harness.moa.integration import MoAProposalOwner
from openjiuwen.harness.moa.state import active_moa_input_origin, active_moa_work_binding
from openjiuwen.harness.task_loop.task_loop_controller import TaskLoopController
from openjiuwen.harness.task_loop.task_loop_event_executor import (
    DEEP_TASK_TYPE,
    TaskLoopEventExecutor,
    build_deep_executor,
)
from openjiuwen.harness.task_loop.task_loop_event_handler import (
    TaskLoopEventHandler,
)
from openjiuwen.harness.task_loop.loop_coordinator import (
    LoopCoordinator,
)
from openjiuwen.harness.schema.config import (
    DeepAgentConfig,
)
from openjiuwen.harness.task_loop.loop_queues import (
    LoopQueues,
)


class FakeSession:
    """Minimal session stub."""

    def __init__(
        self, sid: str = "s1"
    ) -> None:
        self._state: Dict[str, Any] = {}
        self._sid = sid

    def get_session_id(self) -> str:
        return self._sid

    def get_state(
        self, key: Any = None
    ) -> Any:
        if key is None:
            return dict(self._state)
        return self._state.get(key)

    def update_state(
        self, data: dict
    ) -> None:
        self._state.update(data)


class FakeReactAgent:
    """Tracks invoke calls."""

    def __init__(
        self, fail: bool = False
    ) -> None:
        self.invoke_calls: List[
            Dict[str, Any]
        ] = []
        self.agent_callback_manager = (
            FakeCallbackManager()
        )
        self._fail = fail

    async def invoke(
        self,
        inputs: Dict[str, Any],
        session: Any = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        self.invoke_calls.append(inputs)
        if self._fail:
            raise RuntimeError("invoke failed")
        return {
            "output": (
                f"done:{inputs['query']}"
            ),
        }

    async def register_callback(
        self, *args: Any, **kwargs: Any
    ) -> None:
        pass


class FakeCallbackManager:
    """Minimal callback manager stub recording fired events.

    Installed on the DeepAgent (``ctx.fire`` resolves
    ``ctx.agent.agent_callback_manager``), not on the inner react agent.
    """

    def __init__(self) -> None:
        self.fired: List[AgentCallbackEvent] = []
        self.results: List[Optional[Dict[str, Any]]] = []
        self.exceptions: List[BaseException] = []
        self.fail_after_with: Optional[BaseException] = None

    async def execute(
        self,
        event: AgentCallbackEvent,
        ctx: Any,
    ) -> None:
        self.fired.append(event)
        self.results.append(
            dict(getattr(ctx.inputs, "result", None) or {})
        )
        self.exceptions.append(getattr(ctx, "exception", None))
        if (
            self.fail_after_with is not None
            and event == AgentCallbackEvent.AFTER_TASK_ITERATION
        ):
            raise self.fail_after_with

    async def unregister_rail(
        self, rail: Any, agent: Any
    ) -> None:
        pass


class CancellingReactAgent(FakeReactAgent):
    """Inner agent that raises CancelledError, like a timed-out round task."""

    async def invoke(
        self,
        inputs: Dict[str, Any],
        session: Any = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        self.invoke_calls.append(inputs)
        raise asyncio.CancelledError()


def _make_deps(
    config: Optional[ControllerConfig] = None,
) -> Tuple[
    TaskExecutorDependencies, TaskManager
]:
    """Build dependencies with a real
    TaskManager."""
    cfg = config or ControllerConfig()
    tm = TaskManager(config=cfg)
    eq = EventQueue(cfg)
    ce = ContextEngine()

    class FakeAbilityManager:
        pass

    deps = TaskExecutorDependencies(
        config=cfg,
        ability_manager=FakeAbilityManager(),
        context_engine=ce,
        task_manager=tm,
        event_queue=eq,
    )
    return deps, tm


def _make_agent(
    fail: bool = False,
) -> DeepAgent:
    """Build a DeepAgent with fake react agent."""
    agent = DeepAgent(
        AgentCard(name="test", description="t")
    )
    agent.configure(
        DeepAgentConfig(enable_task_loop=True)
    )
    fake = FakeReactAgent(fail=fail)
    agent.set_react_agent(
        fake, initialized=True
    )
    coordinator = LoopCoordinator()
    coordinator.reset()
    handler = TaskLoopEventHandler(agent)
    handler.interaction_queues = LoopQueues()

    class FakeController:
        """Minimal Controller stub."""
        def __init__(self) -> None:
            self.event_handler = handler
            self.event_queue = None

        async def stop(self) -> None:
            pass

    agent._loop_coordinator = coordinator
    agent._loop_controller = FakeController()
    agent._loop_session = None
    return agent


@pytest.mark.asyncio
async def test_executor_init_with_deps() -> None:
    """Executor correctly calls super().__init__ with dependencies."""
    agent = _make_agent()
    deps, tm = _make_deps()

    executor = TaskLoopEventExecutor(
        deps, agent
    )

    assert executor._deep_agent is agent
    assert executor._task_manager is tm
    assert executor._config is deps.config


@pytest.mark.asyncio
async def test_execute_ability_yields_completion() \
        -> None:
    """Normal execution yields a TASK_COMPLETION chunk."""
    agent = _make_agent()
    deps, tm = _make_deps()

    # Add a core task so executor can find it
    session = FakeSession()
    core_task = CoreTask(
        session_id="s1",
        task_id="t1",
        task_type=DEEP_TASK_TYPE,
        description="hello world",
        status=CoreTaskStatus.SUBMITTED,
    )
    await tm.add_task(core_task)

    executor = TaskLoopEventExecutor(
        deps, agent
    )

    chunks = []
    async for chunk in executor.execute_ability(
        "t1", session
    ):
        chunks.append(chunk)

    assert len(chunks) == 1
    assert (
        chunks[0].payload.type
        == EventType.TASK_COMPLETION
    )
    meta = chunks[0].payload.metadata
    assert meta["task_id"] == "t1"
    result_data = chunks[0].payload.data[0].data
    assert "done:hello world" in (
        result_data["output"]
    )

    coord = agent.loop_coordinator
    assert coord is not None


@pytest.mark.asyncio
async def test_execute_ability_passes_session_turn_to_react() -> None:
    """Task-loop execution projects the session TurnState into ReAct inputs."""
    agent = _make_agent()
    deps, task_manager = _make_deps()
    session = FakeSession()
    turn_state = agent._start_turn(session)
    core_task = CoreTask(
        session_id="s1",
        task_id="turn-task",
        task_type=DEEP_TASK_TYPE,
        description="turn work",
        status=CoreTaskStatus.SUBMITTED,
    )
    await task_manager.add_task(core_task)
    executor = TaskLoopEventExecutor(deps, agent)

    _ = [
        chunk
        async for chunk in executor.execute_ability(
            "turn-task",
            session,
        )
    ]

    react_agent = agent.react_agent
    assert react_agent is not None
    assert react_agent.invoke_calls[0]["_turn_state"] is turn_state


@pytest.mark.asyncio
async def test_execute_ability_yields_failure() \
        -> None:
    """Exception in invoke yields a TASK_FAILED chunk."""
    agent = _make_agent(fail=True)
    deps, tm = _make_deps()

    session = FakeSession()
    core_task = CoreTask(
        session_id="s1",
        task_id="t2",
        task_type=DEEP_TASK_TYPE,
        description="will fail",
        status=CoreTaskStatus.SUBMITTED,
    )
    await tm.add_task(core_task)

    executor = TaskLoopEventExecutor(
        deps, agent
    )

    chunks = []
    async for chunk in executor.execute_ability(
        "t2", session
    ):
        chunks.append(chunk)

    assert len(chunks) == 1
    assert (
        chunks[0].payload.type
        == EventType.TASK_FAILED
    )
    meta = chunks[0].payload.metadata
    assert meta["task_id"] == "t2"
    error_text = chunks[0].payload.data[0].text
    assert "invoke failed" in error_text


@pytest.mark.asyncio
async def test_cancel_marks_failed_and_aborts() \
        -> None:
    """cancel() marks TaskPlan failed and requests abort."""
    agent = _make_agent()
    deps, _ = _make_deps()

    executor = TaskLoopEventExecutor(
        deps, agent
    )
    session = FakeSession()

    result = await executor.cancel(
        "t1", session
    )
    assert result is True
    assert agent.loop_coordinator.is_aborted


@pytest.mark.asyncio
async def test_build_deep_executor_factory() \
        -> None:
    """build_deep_executor returns a callable that creates executors."""
    agent = _make_agent()
    deps, _ = _make_deps()

    builder = build_deep_executor(agent)
    executor = builder(deps)

    assert isinstance(
        executor, TaskLoopEventExecutor
    )
    assert executor._deep_agent is agent


def _install_recording_manager(
    agent: DeepAgent,
    fail_after_with: Optional[BaseException] = None,
) -> FakeCallbackManager:
    """Swap in a recording manager on the DeepAgent (what ctx.fire uses)."""
    manager = FakeCallbackManager()
    manager.fail_after_with = fail_after_with
    agent._agent_callback_manager = manager
    return manager


@pytest.mark.asyncio
async def test_cancelled_round_fires_after_once_and_reraises() \
        -> None:
    """A cancelled round still runs AFTER_TASK_ITERATION exactly once.

    Cleanup must carry the cancelled marker so rails can skip heavy work,
    and the CancelledError must propagate (asyncio cancel contract) with no
    TASK_FAILED/TASK_COMPLETION chunk.
    """
    agent = _make_agent()
    agent.set_react_agent(CancellingReactAgent(), initialized=True)
    manager = _install_recording_manager(agent)

    deps, tm = _make_deps()
    session = FakeSession()
    core_task = CoreTask(
        session_id="s1",
        task_id="tc1",
        task_type=DEEP_TASK_TYPE,
        description="will be cancelled",
        status=CoreTaskStatus.SUBMITTED,
    )
    await tm.add_task(core_task)

    executor = TaskLoopEventExecutor(deps, agent)
    chunks: List[Any] = []
    with pytest.raises(asyncio.CancelledError):
        async for chunk in executor.execute_ability("tc1", session):
            chunks.append(chunk)

    assert chunks == []  # cancel is control flow, not a failure chunk

    after_idx = [
        i for i, e in enumerate(manager.fired)
        if e == AgentCallbackEvent.AFTER_TASK_ITERATION
    ]
    assert len(after_idx) == 1
    idx = after_idx[0]
    assert manager.results[idx].get("stop_reason") == "cancelled"
    assert isinstance(
        manager.exceptions[idx], asyncio.CancelledError
    )


@pytest.mark.asyncio
async def test_cancelled_round_cleanup_cancelled_still_reraises() \
        -> None:
    """A cancel landing inside the cleanup fire re-raises, no double fire."""
    agent = _make_agent()
    agent.set_react_agent(CancellingReactAgent(), initialized=True)
    _install_recording_manager(
        agent, fail_after_with=asyncio.CancelledError()
    )

    deps, tm = _make_deps()
    session = FakeSession()
    core_task = CoreTask(
        session_id="s1",
        task_id="tc2",
        task_type=DEEP_TASK_TYPE,
        description="will be cancelled",
        status=CoreTaskStatus.SUBMITTED,
    )
    await tm.add_task(core_task)

    executor = TaskLoopEventExecutor(deps, agent)
    with pytest.raises(asyncio.CancelledError):
        async for _chunk in executor.execute_ability("tc2", session):
            pass

    manager = agent._agent_callback_manager
    assert manager.fired.count(
        AgentCallbackEvent.AFTER_TASK_ITERATION
    ) == 1


@pytest.mark.asyncio
async def test_success_path_unchanged_single_after_event() \
        -> None:
    """The happy path still fires AFTER_TASK_ITERATION exactly once."""
    agent = _make_agent()
    manager = _install_recording_manager(agent)

    deps, tm = _make_deps()
    session = FakeSession()
    core_task = CoreTask(
        session_id="s1",
        task_id="ok1",
        task_type=DEEP_TASK_TYPE,
        description="hello world",
        status=CoreTaskStatus.SUBMITTED,
    )
    await tm.add_task(core_task)

    executor = TaskLoopEventExecutor(deps, agent)
    chunks = []
    async for chunk in executor.execute_ability("ok1", session):
        chunks.append(chunk)

    assert len(chunks) == 1
    assert chunks[0].payload.type == EventType.TASK_COMPLETION
    assert manager.fired.count(
        AgentCallbackEvent.AFTER_TASK_ITERATION
    ) == 1
    assert "stop_reason" not in (
        manager.results[manager.fired.index(
            AgentCallbackEvent.AFTER_TASK_ITERATION
        )]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "execution_data",
    [
        ["s1", "main"],
        ["s1", "main", 1],
        {"session_id": "s1", "subject_id": "main", "token": "ignored"},
    ],
)
async def test_invalid_trajectory_metadata_completes_task_and_restores_moa_binding(
    execution_data: list[str | int] | dict[str, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    agent = _make_agent()
    deps, manager = _make_deps()
    session = FakeSession()
    owner = MoAProposalOwner()
    agent._moa_scope_owner = owner
    previous = owner.begin_work("outer-session")
    scheduled = owner.begin_work("s1")
    task = CoreTask(
        session_id="s1",
        task_id="invalid-trajectory",
        task_type=DEEP_TASK_TYPE,
        description="hello",
        status=CoreTaskStatus.SUBMITTED,
        metadata={
            "_moa_work_binding": scheduled.identity,
            "_moa_input_origin": "internal",
            "_trajectory_execution": execution_data,
        },
    )
    await manager.add_task(task)
    executor = TaskLoopEventExecutor(deps, agent)
    previous_tokens = owner.activate(previous.identity)
    try:
        chunks = []
        async for chunk in executor.execute_ability(task.task_id, session):
            chunks.append(chunk)
            assert current_trajectory_execution() is None
            assert active_moa_work_binding.get() == scheduled.identity
            assert active_moa_input_origin.get() == "internal"

        assert len(chunks) == 1
        assert chunks[0].payload.type == EventType.TASK_COMPLETION
        assert active_moa_work_binding.get() == previous.identity
        assert active_moa_input_origin.get() == previous.origin
        assert "Ignoring invalid trajectory execution metadata for task invalid-trajectory" in caplog.text
    finally:
        owner.reset(previous_tokens)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "token_case",
    ["valid", "wrong_at_submission", "finished_at_submission", "finished_in_queue", "wrong_at_dispatch", "bad_key",
     "no_token", "claim_rejected"],
)
async def test_scheduler_binds_only_current_trajectory_for_target(
    token_case: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = _make_agent()
    deps, manager = _make_deps()
    executor = TaskLoopEventExecutor(deps, agent)
    controller = TaskLoopController()
    controller._card = agent.card
    controller._event_handler = SimpleNamespace(prepare_round=lambda: 1)
    controller._event_queue = SimpleNamespace(publish_event=AsyncMock())
    session = FakeSession()
    target_key = (session.get_session_id(), "main") if token_case == "bad_key" else ("round-owner-session", "team-member")
    owner = begin_trajectory_execution(*target_key)
    parent = begin_trajectory_execution("ancestor-session", "parent")
    submitted = parent if token_case == "wrong_at_submission" else owner
    if token_case in ("no_token", "claim_rejected"):
        submitted = None
    if token_case in ("finished_at_submission", "no_token"):
        finish_trajectory_execution(owner)

    tracer_provider = TracerProvider()
    root = tracer_provider.get_tracer(__name__).start_span(
        "round", attributes={GEN_AI_CONVERSATION_ID: target_key[0], OJ_EXECUTION_SUBJECT_ID: target_key[1]},
    )
    ran = False

    async def run_business(_task_id: str, _session: FakeSession, _tasks: list) -> AsyncIterator[ControllerOutputChunk]:
        nonlocal ran
        ran = True
        with bind_root_span_context(root, session_id=session.get_session_id()):
            with standalone_trajectory_execution(session.get_session_id()):
                execution = current_trajectory_execution()
                if token_case == "no_token":
                    assert execution is not None and execution.key == target_key
                    assert execution != owner
                else:
                    assert execution == (owner if token_case == "valid" else None)
                commit = advance_context_window(
                    session_id=target_key[0],
                    subject_id=target_key[1],
                    window_id="round",
                    messages=[{"message_id": "request"}],
                )
                assert (commit is not None) == (token_case in ("valid", "no_token"))
        yield ControllerOutputChunk(index=0, last_chunk=True)

    monkeypatch.setattr(executor, "_execute_bound_ability", run_business)
    try:
        suppress_key = target_key if token_case == "claim_rejected" else None
        with trajectory_producer(submitted, suppress_key=suppress_key):
            await controller.submit_round(session, "test", trajectory_key=target_key)
        sent = controller._event_queue.publish_event.await_args.args[2]
        assert sent.metadata["_trajectory_subject_key"] == list(target_key)
        if token_case in ("wrong_at_submission", "finished_at_submission", "claim_rejected"):
            assert "_trajectory_execution" not in sent.metadata
            assert sent.metadata["_trajectory_execution_rejected"] is True
        elif token_case == "no_token":
            assert "_trajectory_execution" not in sent.metadata
            assert "_trajectory_execution_rejected" not in sent.metadata
        else:
            assert sent.metadata["_trajectory_execution"] == [*owner.key, owner.token]

        if token_case in ("finished_in_queue", "claim_rejected"):
            finish_trajectory_execution(owner)
        if token_case == "wrong_at_dispatch":
            sent.metadata["_trajectory_execution"] = [*parent.key, parent.token]
        if token_case == "bad_key":
            sent.metadata["_trajectory_subject_key"] = ["invalid"]

        task = CoreTask(
            session_id=session.get_session_id(),
            task_id="trajectory-round",
            task_type=DEEP_TASK_TYPE,
            description="test",
            status=CoreTaskStatus.SUBMITTED,
            metadata=sent.metadata,
        )
        await manager.add_task(task)
        with trajectory_producer(parent):
            chunks = [chunk async for chunk in executor.execute_ability(task.task_id, session)]
            assert current_trajectory_execution() == parent
        assert ran and len(chunks) == 1
    finally:
        finish_trajectory_execution(owner)
        finish_trajectory_execution(parent)
        root.end()
        tracer_provider.shutdown()
