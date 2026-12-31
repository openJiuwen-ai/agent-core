# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Goal execution through the factory, interaction supervisor, and real tools."""
from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any

import pytest

from openjiuwen.core.foundation.llm import (
    AssistantMessage,
    Model,
    ModelClientConfig,
    ModelRequestConfig,
)
from openjiuwen.core.foundation.llm.schema.message_chunk import AssistantMessageChunk
from openjiuwen.core.runner import Runner
from openjiuwen.core.session.agent import Session, create_agent_session
from openjiuwen.core.single_agent.rail.base import AgentRail
from openjiuwen.harness import create_deep_agent
from openjiuwen.harness.deep_agent import DeepAgent
from openjiuwen.harness.goal.schema import GoalRecord, GoalStatus
from openjiuwen.harness.moa import MoAConfig
from openjiuwen.harness.rails.task_completion_rail import TaskCompletionRail
from openjiuwen.harness.schema.interaction import (
    InteractionControlLock,
    InteractionOutputStream,
    OutputLease,
    OutputLeaseManager,
    RoundOutcome,
    RoundWorkItem,
)
from tests.unit_tests.fixtures.mock_llm import create_text_response, create_tool_call_response
from tests.unit_tests.harness.moa.helpers import agent as create_moa_test_agent


def _report(status: str) -> AssistantMessage:
    return create_tool_call_response(
        "submit_goal_report",
        json.dumps({"status": status, "evidence": f"Verified {status} progress"}),
        tool_call_id=f"report-{uuid.uuid4().hex}",
    )


class _ScriptModel:
    """Separate main/assessor scripts, optionally sharing one response queue."""

    def __init__(self, statuses: list[str], *, shared: bool = False) -> None:
        self.responses: list[AssistantMessage] = []
        for status in statuses:
            self.responses.extend([_report(status), create_text_response("Attempt finished.")])
        self.assessment = create_text_response(
            json.dumps({"status": "complete", "evidence": "Independent verification passed"})
        )
        if shared:
            self.responses.append(self.assessment)
        self.shared = shared
        self.main_calls = 0
        self.assessor_calls = 0

    def _next(self) -> AssistantMessage:
        if not self.responses:
            raise AssertionError("Unexpected extra model call after the scripted goal")
        return self.responses.pop(0)

    async def stream(self, *args: Any, **kwargs: Any) -> AsyncIterator[AssistantMessageChunk]:
        self.main_calls += 1
        response = self._next()
        yield AssistantMessageChunk(
            content=response.content,
            tool_calls=response.tool_calls,
            usage_metadata=response.usage_metadata,
        )

    async def invoke(self, *args: Any, **kwargs: Any) -> AssistantMessage:
        self.assessor_calls += 1
        return self._next() if self.shared else self.assessment


class _InitCaptureRail(AgentRail):
    def __init__(self) -> None:
        super().__init__()
        self.init_count = 0

    def init(self, agent: Any) -> None:
        self.init_count += 1


def _make_agent(
    monkeypatch: pytest.MonkeyPatch,
    script: _ScriptModel,
    *,
    rails: list[AgentRail] | None = None,
    moa_enabled: bool = False,
    enable_task_loop: bool = True,
) -> DeepAgent:
    model = Model(
        model_client_config=ModelClientConfig(
            client_provider="OpenAI",
            api_key="test-key",
            api_base="http://unused.invalid",
            verify_ssl=False,
        ),
        model_config=ModelRequestConfig(model="scripted-goal-model"),
    )
    monkeypatch.setattr(Model, "invoke", script.invoke)
    monkeypatch.setattr(Model, "stream", script.stream)
    monkeypatch.setattr("openjiuwen.harness.deep_agent.schedule_image_support_probe", lambda model: None)
    if moa_enabled:
        return create_moa_test_agent(
            model, MoAConfig(reference_models=(model,)), rails=rails, enable_task_loop=enable_task_loop,
        )
    return create_deep_agent(
        model=model,
        auto_create_workspace=False,
        enable_sys_operation=False,
        enable_security_rail=False,
        enable_model_anomaly_detection_rail=False,
        enable_tool_resilience_rail=False,
        enable_task_loop=enable_task_loop,
        rails=rails,
    )


async def _run_goal(
    agent: DeepAgent,
    *,
    max_attempts: int = 10,
    session: Session | None = None,
) -> tuple[GoalRecord, list[Any]]:
    if session is None:
        session = create_agent_session(session_id=f"goal-start-{uuid.uuid4().hex}", card=agent.card)
        await session.pre_run(inputs={})
    await agent.start(session=session)
    await agent.goal_manager.set("Finish the three verified steps", max_attempts=max_attempts)
    stream = await agent.attach_output()
    assert stream is not None

    async def collect() -> list[Any]:
        return [item async for item in stream]

    outputs = await asyncio.wait_for(collect(), timeout=10)
    # A terminal goal.updated event can precede round cleanup and stream forwarding.
    async def wait_for_idle() -> None:
        while agent.active_round is not None or agent._interaction_round_task is not None:
            await asyncio.sleep(0)

    await asyncio.wait_for(wait_for_idle(), timeout=5)
    if agent._interaction_emit_tasks:
        await asyncio.gather(*agent._interaction_emit_tasks)
    return await agent.goal_manager.get(), outputs


@pytest.mark.parametrize(
    ("shared", "moa_enabled"),
    [(True, False), (False, False), (False, True)],
    ids=["shared-script", "independent-assessor", "moa-enabled"],
)
@pytest.mark.asyncio
async def test_cold_start_hybrid_consumes_each_report_once(
    monkeypatch: pytest.MonkeyPatch, shared: bool, moa_enabled: bool,
) -> None:
    """CONTINUE cannot invoke an assessor whose independent answer is COMPLETE."""
    script = _ScriptModel(["continue", "continue", "complete"], shared=shared)
    agent = _make_agent(monkeypatch, script, moa_enabled=moa_enabled)
    await Runner.start()
    try:
        session = await _start_agent(agent)
        rail, = agent.find_pending_rails_by_type(TaskCompletionRail)
        assert isinstance(rail, TaskCompletionRail)
        assert not agent.is_registered_rail(rail)
        report_card = agent.ability_manager.get("submit_goal_report")
        current_card = agent.ability_manager.get("get_current_goal")
        sink = rail._goal_report_sink
        assert report_card is not None and current_card is not None and sink is not None

        record, outputs = await _run_goal(agent, session=session)

        assert record.status is GoalStatus.COMPLETED
        assert record.attempt_count == 3
        assert (script.main_calls, script.assessor_calls) == (6, 1)
        assert agent.find_pending_rails_by_type(TaskCompletionRail) == []
        assert agent.ability_manager.get("submit_goal_report") is report_card
        assert agent.ability_manager.get("get_current_goal") is current_card
        assert rail._goal_report_sink is sink
        _assert_completion_callbacks(agent, rail)
        assert not agent.event_manager.has_pending_work()
        assert all(getattr(item, "type", None) != "execution.error" for item in outputs)
    finally:
        await agent.stop()
        agent.ability_manager.teardown_tools()
        await Runner.stop()


@pytest.mark.asyncio
async def test_continue_reports_reach_max_attempts_without_assessor(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _ScriptModel(["continue", "continue"])
    agent = _make_agent(monkeypatch, script)
    await Runner.start()
    try:
        record, outputs = await _run_goal(agent, max_attempts=2)

        assert record.status is GoalStatus.BLOCKED
        assert record.attempt_count == 2
        assert (script.main_calls, script.assessor_calls) == (4, 0)
        assert not agent.event_manager.has_pending_work()
        assert all(getattr(item, "type", None) != "execution.error" for item in outputs)
    finally:
        await agent.stop()
        agent.ability_manager.teardown_tools()
        await Runner.stop()


def _assert_completion_callbacks(agent: DeepAgent, rail: TaskCompletionRail) -> None:
    for event in rail.get_callbacks():
        owners = []
        for target in (agent, agent.react_agent):
            key = f"{target._instance_id}_{event}"
            owners.extend(
                callback.callback.__self__
                for callback in Runner.callback_framework._callbacks.get(key, [])
                if isinstance(getattr(callback.callback, "__self__", None), TaskCompletionRail)
            )
        assert owners == [rail], f"Expected exactly one TaskCompletionRail callback for {event}"


class _DependencyRail(_InitCaptureRail):
    priority = 95


class _CustomCompletionRail(TaskCompletionRail):
    priority = 90

    def __init__(self, dependency: _DependencyRail | None = None) -> None:
        super().__init__(completion_promise="CUSTOM")
        self.dependency = dependency
        self.init_count = 0
        self.uninit_count = 0

    def init(self, agent: Any) -> None:
        if self.dependency is not None:
            assert self.dependency.init_count > 0
        self.init_count += 1
        super().init(agent)

    def uninit(self, agent: Any) -> None:
        self.uninit_count += 1
        super().uninit(agent)


class _OtherCompletionRail(_CustomCompletionRail):
    pass


def _configure_rails(agent: DeepAgent, rails: list[AgentRail] | None) -> None:
    agent.configure(replace(agent.deep_config, rails=rails))


async def _start_agent(agent: DeepAgent) -> Session:
    session = create_agent_session(session_id=f"goal-compat-{uuid.uuid4().hex}", card=agent.card)
    await session.pre_run(inputs={})
    await agent.start(session=session)
    return session


async def _close_agent(agent: DeepAgent) -> None:
    await agent.stop()
    agent.ability_manager.teardown_tools()
    await Runner.stop()


@asynccontextmanager
async def _first_goal_boundary(
    monkeypatch: pytest.MonkeyPatch,
    *,
    stop_during_resume: bool = False,
) -> AsyncIterator[tuple[DeepAgent, Session, InteractionOutputStream, asyncio.Event]]:
    """Hold the first round between its CONTINUE assessment and final cleanup."""
    script = _ScriptModel(["continue", "complete"])
    agent = _make_agent(monkeypatch, script)
    ready = asyncio.Event()
    release = asyncio.Event()
    run_round = agent.run_one_round

    async def hold_first_round(work: RoundWorkItem, task_id: str, session: Session) -> RoundOutcome:
        outcome = await run_round(work, task_id, session)
        if not ready.is_set():
            ready.set()
            await release.wait()
        return outcome

    monkeypatch.setattr(agent, "run_one_round", hold_first_round)
    await Runner.start()
    try:
        session = await _start_agent(agent)
        stream = await agent.attach_output()
        assert stream is not None
        await agent.goal_manager.set("Verify two steps")
        async with asyncio.timeout(20):
            await ready.wait()
            yield agent, session, stream, release
        assert not agent.event_manager.has_pending_work()
        if stop_during_resume:
            assert not agent.has_output_stream()
            assert script.main_calls == 2
            return
        record = await agent.goal_manager.get()
        assert record.status is GoalStatus.COMPLETED
        assert record.attempt_count == 2
        assert script.main_calls == 4
    finally:
        release.set()
        await _close_agent(agent)


@pytest.mark.asyncio
async def test_resume_during_round_cleanup_keeps_existing_reader(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _first_goal_boundary(monkeypatch) as (agent, _, stream, release):
        paused = await agent.goal_manager.pause()
        assert await agent.attach_output() is None
        resumed = await agent.goal_manager.resume()
        assert resumed.revision == paused.revision
        assert not agent.event_manager.has_pending_work()
        release.set()
        assert [item async for item in stream]


def _watch_stream_finish(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    finished = asyncio.Event()
    finish = OutputLeaseManager.finish_current

    async def finish_stream(output: OutputLeaseManager) -> None:
        await finish(output)
        finished.set()

    monkeypatch.setattr(OutputLeaseManager, "finish_current", finish_stream)
    return finished


@pytest.mark.asyncio
async def test_resume_attaches_while_previous_reader_drains(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _first_goal_boundary(monkeypatch) as (agent, _, old_stream, release):
        finished = _watch_stream_finish(monkeypatch)
        await agent.goal_manager.pause()
        release.set()
        await finished.wait()
        stream = await agent.attach_output()
        assert stream is not None
        assert await agent.attach_output() is None
        await agent.goal_manager.resume()
        assert [item async for item in old_stream]
        assert [item async for item in stream]


@pytest.mark.asyncio
async def test_resume_reuses_reader_after_idle_finish_between_get_and_resume(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _first_goal_boundary(monkeypatch) as (agent, _, stream, release):
        finished = _watch_stream_finish(monkeypatch)
        await agent.goal_manager.pause()
        assert await agent.attach_output() is None
        assert (await agent.goal_manager.get()).status is GoalStatus.PAUSED
        release.set()
        # No control request is queued while the host awaits unrelated work.
        await finished.wait()
        await agent.goal_manager.resume()
        assert [item async for item in stream]


@pytest.mark.parametrize("stop", [False, True])
@pytest.mark.asyncio
async def test_resume_commit_holds_reader_until_commit_or_stop(monkeypatch: pytest.MonkeyPatch, stop: bool) -> None:
    saving = asyncio.Event()
    saved = asyncio.Event()
    observing = asyncio.Event()
    next_item = OutputLeaseManager.next_item

    async def watch_reader(output: OutputLeaseManager, lease: OutputLease) -> Any:
        if lease.finishing and not lease.queue:
            observing.set()
        return await next_item(output, lease)

    async with _first_goal_boundary(monkeypatch, stop_during_resume=stop) as (agent, session, stream, release):
        finished = _watch_stream_finish(monkeypatch)
        await agent.goal_manager.pause()
        assert await agent.attach_output() is None
        release.set()
        await finished.wait()
        commit = session.commit

        async def hold_commit() -> None:
            saving.set()
            await saved.wait()
            await commit()

        async def read_stream() -> None:
            assert [item async for item in stream]

        monkeypatch.setattr(session, "commit", hold_commit)
        monkeypatch.setattr(OutputLeaseManager, "next_item", watch_reader)
        async with asyncio.TaskGroup() as group:
            group.create_task(agent.goal_manager.resume())
            await saving.wait()
            reader = group.create_task(read_stream())
            try:
                await observing.wait()
                assert not reader.done()
                if stop:
                    await agent.stop()
                    async with asyncio.timeout(2):
                        await reader
            finally:
                saved.set()


@pytest.mark.asyncio
async def test_resume_after_stream_end_waits_for_new_reader(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _first_goal_boundary(monkeypatch) as (agent, _, stream, release):
        await agent.goal_manager.pause()
        assert await agent.attach_output() is None
        release.set()
        assert [item async for item in stream]
        assert not agent.has_output_stream()
        await agent.goal_manager.resume()
        assert not agent.event_manager.has_pending_work()
        new_stream = await agent.attach_output()
        assert new_stream is not None
        assert [item async for item in new_stream]


@pytest.mark.asyncio
async def test_idle_close_yields_to_queued_goal_resume(monkeypatch: pytest.MonkeyPatch) -> None:
    """An attach that found a live reader must not lose it before get → resume."""
    saving = asyncio.Event()
    saved = asyncio.Event()
    attaching = asyncio.Event()
    closing = asyncio.Event()
    when_idle = InteractionControlLock.when_idle

    @asynccontextmanager
    async def observe_idle(lock: InteractionControlLock) -> AsyncIterator[None]:
        closing.set()
        async with when_idle(lock):
            yield

    async with _first_goal_boundary(monkeypatch) as (agent, session, stream, release):
        commit = session.commit

        async def pause_commit() -> None:
            saving.set()
            await saved.wait()
            await commit()

        async def resume() -> None:
            attaching.set()
            assert await agent.attach_output() is None
            assert (await agent.goal_manager.get()).status is GoalStatus.PAUSED
            await agent.goal_manager.resume()

        monkeypatch.setattr(InteractionControlLock, "when_idle", observe_idle)
        monkeypatch.setattr(session, "commit", pause_commit)
        async with asyncio.TaskGroup() as group:
            group.create_task(agent.goal_manager.pause())
            try:
                await saving.wait()
                group.create_task(resume())
                await attaching.wait()
                release.set()
                await closing.wait()
            finally:
                saved.set()
        assert [item async for item in stream]


@pytest.mark.parametrize("close_early", [True, False])
@pytest.mark.asyncio
async def test_finished_output_cannot_consume_or_close_next_stream(close_early: bool) -> None:
    output = OutputLeaseManager()
    old = await output.attach()
    assert old is not None
    await output.emit("tail")
    await output.finish_current()
    assert await output.attach() is None
    current = await output.attach(resume_goal=True)
    assert current is not None
    await output.emit("late", expected_token=old.token)
    await output.emit("next")
    async with asyncio.timeout(5):
        if not close_early:
            assert await output.next_item(old) == "tail"
            assert await output.next_item(old) is None
        assert not await output.detach(old.token)
        assert old.closed.is_set()
        assert output.current_token() == current.token
        await output.finish_current()
        assert await output.next_item(current) == "next"
        assert await output.next_item(current) is None


@pytest.mark.asyncio
async def test_resume_keeps_buffered_tail_and_only_observes_final_end() -> None:
    output = OutputLeaseManager()
    lease = await output.attach()
    assert lease is not None
    await output.emit("first")
    await output.finish_current()
    async with output.resume_goal_output() as ready:
        assert ready
    await output.emit("second")
    await output.finish_current()
    async with asyncio.timeout(5):
        assert await output.next_item(lease) == "first"
        assert await output.next_item(lease) == "second"
        assert await output.next_item(lease) is None
    async with output.resume_goal_output() as ready:
        assert not ready


@pytest.mark.asyncio
async def test_failed_resume_releases_reader_after_drain() -> None:
    output = OutputLeaseManager()
    lease = await output.attach()
    assert lease is not None
    await output.finish_current()
    waiting = asyncio.Event()

    async def read_end() -> None:
        waiting.set()
        assert await output.next_item(lease) is None

    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        with pytest.raises(RuntimeError, match="commit failed"):
            async with output.resume_goal_output() as ready:
                assert ready
                reader = group.create_task(read_end())
                await waiting.wait()
                assert not reader.done()
                raise RuntimeError("commit failed")
    assert lease.closed.is_set()


@pytest.mark.asyncio
async def test_resume_does_not_reopen_background_or_shutdown_output() -> None:
    output = OutputLeaseManager()
    lease = await output.attach(background_request_id="background")
    assert lease is not None
    async with output.resume_goal_output() as ready:
        assert not ready
    await output.finish_current()
    async with output.resume_goal_output() as ready:
        assert not ready
    assert lease.finishing
    await output.shutdown()
    async with output.resume_goal_output() as ready:
        assert not ready


@pytest.mark.asyncio
async def test_shutdown_closes_current_and_draining_readers() -> None:
    output = OutputLeaseManager()
    old = await output.attach()
    assert old is not None
    await output.emit("tail")
    await output.finish_current()
    current = await output.attach(resume_goal=True)
    assert current is not None
    await output.shutdown()
    assert old.closed.is_set() and current.closed.is_set()
    assert await output.next_item(old) is None
    assert await output.attach() is None


@pytest.mark.asyncio
async def test_cancelled_control_does_not_prevent_idle_close() -> None:
    lock = InteractionControlLock()
    waiting = asyncio.Event()

    async def request() -> None:
        waiting.set()
        async with lock:
            pytest.fail("The cancelled request must not acquire the lock")

    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        async with lock:
            task = group.create_task(request())
            await waiting.wait()
            task.cancel()
        async with lock.when_idle():
            assert lock.locked()
    assert not lock.locked()


@pytest.mark.parametrize("entrypoint", ["invoke", "stream"])
@pytest.mark.asyncio
async def test_reconfigure_keeps_one_set_of_completion_callbacks(
    monkeypatch: pytest.MonkeyPatch, entrypoint: str,
) -> None:
    rail = _CustomCompletionRail()
    script = _ScriptModel([])
    script.responses.extend(create_text_response("Probe output.") for _ in range(3))
    agent = _make_agent(monkeypatch, script, enable_task_loop=False)
    agent.configure(replace(agent.deep_config, rails=[rail]))
    await Runner.start()
    try:
        for prompt in (None, "First update.", "Second update."):
            if prompt is not None:
                agent.configure(replace(agent.deep_config, system_prompt=prompt))
            if entrypoint == "invoke":
                await agent.invoke({"query": "Probe completion callbacks."})
            else:
                async for _ in agent.stream({"query": "Probe completion callbacks."}):
                    pass
            assert agent.find_rails_by_type((TaskCompletionRail,)) == [rail]
            _assert_completion_callbacks(agent, rail)
        assert (rail.init_count, rail.uninit_count) == (3, 0)
    finally:
        await _close_agent(agent)


@pytest.mark.parametrize("entrypoint", ["start", "add_rail", "configure"])
@pytest.mark.asyncio
async def test_failed_early_goal_tool_binding_retries_on_first_round(
    monkeypatch: pytest.MonkeyPatch, entrypoint: str,
) -> None:
    rail = _CustomCompletionRail()
    script = _ScriptModel(["continue", "continue", "complete"])
    agent = _make_agent(monkeypatch, script, enable_task_loop=False)
    await Runner.start()
    try:
        if entrypoint == "start":
            agent.add_rail(rail)
        else:
            await agent.ensure_initialized()
            session = await _start_agent(agent)
            original = agent._task_completion_rail
            assert original is not None
            await agent.unregister_rail(original)

        add_ability = agent.ability_manager.add_ability
        failed = False

        def fail_second_registration_once(card: Any, tool: Any) -> Any:
            nonlocal failed
            if not failed and card.name == "get_current_goal":
                failed = True
                raise RuntimeError("Cannot register the second Goal tool")
            return add_ability(card, tool)

        monkeypatch.setattr(agent.ability_manager, "add_ability", fail_second_registration_once)
        if entrypoint == "start":
            session = await _start_agent(agent)
        elif entrypoint == "add_rail":
            assert agent.add_rail(rail) is agent
        else:
            assert agent.configure(replace(agent.deep_config, rails=[rail])) is agent

        assert failed
        assert agent.find_pending_rails_by_type(TaskCompletionRail) == [rail]
        assert agent.ability_manager.get("submit_goal_report") is None
        assert agent.ability_manager.get("get_current_goal") is None

        record, outputs = await _run_goal(agent, session=session)

        assert record.status is GoalStatus.COMPLETED
        assert record.attempt_count == 3
        assert (script.main_calls, script.assessor_calls) == (6, 1)
        assert all(getattr(item, "type", None) != "execution.error" for item in outputs)
        assert agent.find_pending_rails_by_type(TaskCompletionRail) == []
        assert agent.ability_manager.get("submit_goal_report") is not None
        assert agent.ability_manager.get("get_current_goal") is not None
        _assert_completion_callbacks(agent, rail)
    finally:
        await _close_agent(agent)


@pytest.mark.parametrize("stage", ["no-task-loop", "before-start", "already-started"])
@pytest.mark.asyncio
async def test_pending_completion_rail_mounts_after_agent_was_initialized(
    monkeypatch: pytest.MonkeyPatch, stage: str,
) -> None:
    script = _ScriptModel(["continue", "continue", "complete"])
    agent = _make_agent(monkeypatch, script)
    if stage == "no-task-loop":
        agent.configure(replace(agent.deep_config, rails=None, enable_task_loop=False))

    await Runner.start()
    try:
        await agent.ensure_initialized()
        session = await _start_agent(agent) if stage == "already-started" else None
        if stage != "no-task-loop":
            original = agent._task_completion_rail
            assert original is not None
            await agent.unregister_rail(original)

        replacement = TaskCompletionRail()
        agent.add_rail(replacement)
        if session is None:
            session = await _start_agent(agent)

        assert agent.find_pending_rails_by_type(TaskCompletionRail) == [replacement]
        assert not agent.is_registered_rail(replacement)
        report_card = agent.ability_manager.get("submit_goal_report")
        current_card = agent.ability_manager.get("get_current_goal")
        sink = replacement._goal_report_sink
        assert report_card is not None and current_card is not None and sink is not None
        report_tool = Runner.resource_mgr.get_tool(tool_id=report_card.id, session=session)
        current_tool = Runner.resource_mgr.get_tool(tool_id=current_card.id, session=session)
        assert (await report_tool.invoke({"status": "continue"}))["result"] == "report_accepted"
        assert sink.consume() is not None
        assert (await current_tool.invoke({}))["has_goal"] is False

        record, outputs = await _run_goal(agent, session=session)

        assert record.status is GoalStatus.COMPLETED
        assert record.attempt_count == 3
        assert (script.main_calls, script.assessor_calls) == (6, 1)
        assert all(getattr(item, "type", None) != "execution.error" for item in outputs)
        assert agent.find_pending_rails_by_type(TaskCompletionRail) == []
        assert agent.ability_manager.get("submit_goal_report") is report_card
        assert agent.ability_manager.get("get_current_goal") is current_card
        assert replacement._goal_report_sink is sink
        _assert_completion_callbacks(agent, replacement)
    finally:
        await _close_agent(agent)


@pytest.mark.asyncio
async def test_start_keeps_custom_init_in_priority_order(monkeypatch: pytest.MonkeyPatch) -> None:
    dependency = _DependencyRail()
    custom = _CustomCompletionRail(dependency)
    script = _ScriptModel(["continue", "continue", "complete"])
    agent = _make_agent(monkeypatch, script, rails=[custom, dependency])
    await Runner.start()
    try:
        session = await _start_agent(agent)
        assert (dependency.init_count, custom.init_count) == (0, 0)
        assert agent.find_pending_rails_by_type(TaskCompletionRail) == [custom]
        assert not agent.is_registered_rail(custom)
        report_card = agent.ability_manager.get("submit_goal_report")
        current_card = agent.ability_manager.get("get_current_goal")
        sink = custom._goal_report_sink
        assert report_card is not None and current_card is not None and sink is not None
        report_tool = Runner.resource_mgr.get_tool(tool_id=report_card.id, session=session)
        current_tool = Runner.resource_mgr.get_tool(tool_id=current_card.id, session=session)
        assert (await report_tool.invoke({"status": "continue"}))["result"] == "report_accepted"
        assert sink.consume() is not None
        assert (await current_tool.invoke({}))["has_goal"] is False

        record, outputs = await _run_goal(agent, session=session)

        assert record.status is GoalStatus.COMPLETED
        assert record.attempt_count == 3
        assert (script.main_calls, script.assessor_calls) == (6, 1)
        assert all(getattr(item, "type", None) != "execution.error" for item in outputs)
        assert (dependency.init_count, custom.init_count) == (1, 1)
        assert agent.find_pending_rails_by_type(TaskCompletionRail) == []
        assert agent.ability_manager.get("submit_goal_report") is report_card
        assert agent.ability_manager.get("get_current_goal") is current_card
        assert custom._goal_report_sink is sink
        _assert_completion_callbacks(agent, custom)
    finally:
        await _close_agent(agent)


@pytest.mark.parametrize("stage", ["before-start", "queued", "mounted"])
@pytest.mark.asyncio
async def test_partial_config_preserves_custom_rail_and_sink(
    monkeypatch: pytest.MonkeyPatch, stage: str,
) -> None:
    custom = _CustomCompletionRail()
    script = _ScriptModel(["continue", "continue", "complete"])
    agent = _make_agent(monkeypatch, script, rails=[custom])
    await Runner.start()
    try:
        session = None if stage == "before-start" else await _start_agent(agent)
        if stage == "mounted":
            await agent._ensure_initialized()
        sink = custom._goal_report_sink
        for rails in ([], [_InitCaptureRail()], [], [_InitCaptureRail()]):
            _configure_rails(agent, rails)
            if session is not None:
                assert agent.find_rails_by_type((TaskCompletionRail,)) == [custom]
        record, _ = await _run_goal(agent, session=session)
        assert record.status is GoalStatus.COMPLETED
        assert record.attempt_count == 3
        assert (script.main_calls, script.assessor_calls) == (6, 1)
        if sink is not None:
            assert custom._goal_report_sink is sink
        _assert_completion_callbacks(agent, custom)
    finally:
        await _close_agent(agent)


@pytest.mark.asyncio
async def test_start_keeps_explicitly_registered_rail_over_queued_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rail = _CustomCompletionRail()
    agent = _make_agent(monkeypatch, _ScriptModel([]))
    await Runner.start()
    try:
        assert agent.find_pending_rails_by_type(TaskCompletionRail)
        await agent.register_rail(rail)
        session = await _start_agent(agent)

        assert agent.find_pending_rails_by_type(TaskCompletionRail) == []
        card = agent.ability_manager.get("submit_goal_report")
        tool = Runner.resource_mgr.get_tool(tool_id=card.id, session=session)
        assert (await tool.invoke({"status": "continue"}))["result"] == "report_accepted"
        assert rail._goal_report_sink.consume() is not None
        await agent.ensure_initialized()
        _assert_completion_callbacks(agent, rail)
    finally:
        await _close_agent(agent)


@pytest.mark.asyncio
async def test_start_keeps_one_occurrence_of_the_explicit_queued_rail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    earlier, selected = _CustomCompletionRail(), _OtherCompletionRail()
    agent = _make_agent(monkeypatch, _ScriptModel([]))
    _configure_rails(agent, [earlier, selected, selected])
    await Runner.start()
    try:
        assert len(agent.find_pending_rails_by_type(TaskCompletionRail)) > 1
        await _start_agent(agent)
        assert agent.find_pending_rails_by_type(TaskCompletionRail) == [selected]
        await agent.ensure_initialized()
        assert (earlier.init_count, selected.init_count) == (0, 1)
        _assert_completion_callbacks(agent, selected)
    finally:
        await _close_agent(agent)


@pytest.mark.asyncio
async def test_start_without_task_loop_mounts_the_fallback_immediately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = _make_agent(monkeypatch, _ScriptModel([]))
    agent.configure(replace(agent.deep_config, enable_task_loop=False, rails=None))
    await Runner.start()
    try:
        await _start_agent(agent)
        assert agent.find_pending_rails_by_type(TaskCompletionRail) == []
        assert agent.ability_manager.get("submit_goal_report") is not None
        _assert_completion_callbacks(agent, agent._task_completion_rail)
    finally:
        await _close_agent(agent)


@pytest.mark.asyncio
async def test_adding_completion_rail_during_interaction_keeps_the_current_stop_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    current = TaskCompletionRail(max_rounds=3, completion_promise="OLD", required_confirmations=1)
    queued = TaskCompletionRail(max_rounds=3, completion_promise="NEW", required_confirmations=2)
    script = _ScriptModel([])
    script.responses.append(create_text_response("<promise>NEW</promise>"))
    agent = _make_agent(monkeypatch, script, rails=[current])
    await Runner.start()
    try:
        await agent.ensure_initialized()
        session = await _start_agent(agent)
        agent.add_rail(queued)
        agent.loop_controller.enqueue_follow_up("normal continuation")
        work = RoundWorkItem.user(request_id="normal", inputs={"query": "ordinary request"})
        outcome = await asyncio.wait_for(agent.run_one_round(work, "normal", session), timeout=10)

        assert outcome.error_code is None
        assert outcome.next_work is not None
        assert outcome.next_work.query == "normal continuation"
        assert agent.find_pending_rails_by_type(TaskCompletionRail) == [queued]
        _assert_completion_callbacks(agent, current)
    finally:
        await _close_agent(agent)


@pytest.mark.parametrize("removal", ["remove", "strip", "unregister", "full-config", "replace"])
@pytest.mark.asyncio
async def test_pending_goal_tools_are_cleaned_without_custom_uninit(
    monkeypatch: pytest.MonkeyPatch, removal: str,
) -> None:
    custom = _CustomCompletionRail()
    agent = _make_agent(monkeypatch, _ScriptModel(["complete"]), rails=[custom])
    await Runner.start()
    try:
        session = await _start_agent(agent)
        old_tools = list(custom._goal_tools)
        assert len(old_tools) == 2
        if removal == "remove":
            agent.remove_pending_rail(custom)
        elif removal == "strip":
            agent.strip_rails_by_type((TaskCompletionRail,))
        elif removal == "unregister":
            await agent.unregister_rail(custom)
        elif removal == "full-config":
            _configure_rails(agent, None)
        else:
            agent.add_rail(_OtherCompletionRail())
        assert custom.init_count == custom.uninit_count == 0
        assert custom._goal_tools == []
        for tool in old_tools:
            assert agent.ability_manager.get(tool.card.name) is not tool.card
        pending = agent.find_pending_rails_by_type(TaskCompletionRail)
        if pending:
            current = pending[0]
            card = agent.ability_manager.get("submit_goal_report")
            assert card is current._goal_tools[0].card
            resource = Runner.resource_mgr.get_tool(tool_id=card.id, session=session)
            assert resource._sink is current._goal_report_sink
    finally:
        await _close_agent(agent)


@pytest.mark.asyncio
async def test_completion_callbacks_stay_single_after_later_init_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    class FailingRail(AgentRail):
        priority = 0

        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        def init(self, agent: Any) -> None:
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("retry initialization")

    custom = _CustomCompletionRail()
    failing = FailingRail()
    agent = _make_agent(monkeypatch, _ScriptModel(["complete"]), rails=[custom, failing])
    await Runner.start()
    try:
        session = await _start_agent(agent)
        with pytest.raises(RuntimeError, match="retry initialization"):
            await agent._ensure_initialized()
        _assert_completion_callbacks(agent, custom)
        sink = custom._goal_report_sink
        _configure_rails(agent, [custom])
        await agent._ensure_initialized()
        assert custom.init_count == 2
        card = agent.ability_manager.get("submit_goal_report")
        tool = Runner.resource_mgr.get_tool(tool_id=card.id, session=session)
        assert tool._sink is sink
        assert agent.find_rails_by_type((TaskCompletionRail,)) == [custom]
        _assert_completion_callbacks(agent, custom)
    finally:
        await _close_agent(agent)
