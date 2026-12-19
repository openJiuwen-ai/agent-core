# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Behavior tests for the HarnessProtocol-to-MemberRuntime bridge."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from types import SimpleNamespace
from typing import Any

import pytest

from openjiuwen.agent_teams.agent.member_runtime import MemberRuntime
from openjiuwen.agent_teams.inbound_render import render_clock
from openjiuwen.agent_teams.team_context import ClaimedNotice
from openjiuwen.agent_teams.timefmt import format_absolute_time
from openjiuwen.agent_teams.external.member_runtime import (
    ExternalHarnessMemberRuntime,
    TeamContextAwareRuntime,
    _bind_harness_trajectory_recorder,
)
from openjiuwen.agent_teams.agent.team_agent import team_member_execution_subject
from openjiuwen.core.sys_operation.execution_environment import ExecutionEnvironment
from openjiuwen.extensions.observability.semconv import AT_MEMBER_NAME, AT_TEAM_NAME
from openjiuwen.extensions.observability.span_context import (
    advance_context_window,
    begin_trajectory_execution,
    current_context_window_messages,
    current_trajectory_execution,
    finish_trajectory_execution,
)
from openjiuwen.harness_protocol import (
    AbortMode,
    DeliveryMode,
    EventBufferConfig,
    HarnessCapability,
    HarnessCard,
    HarnessContext,
    HarnessEvent,
    HarnessInput,
    HarnessProtocol,
    HarnessState,
    HarnessStateError,
    HostCapability,
    InteractionResponseStatus,
    ItemEventKind,
    ItemLifecycleEvent,
    OutputChannel,
    OutputEvent,
    OutputKind,
    OutputOperation,
    ProviderEvent,
    ProviderInteractionRequest,
    ResumePolicy,
    SendReceipt,
    StateChangedEvent,
    TurnEventKind,
    TurnLifecycleEvent,
    TurnResult,
    TurnStatus,
    UnsupportedHarnessCapabilityError,
)
from openjiuwen.harness_providers.trajectory import HarnessTrajectoryRecorder
from tests.test_logger import logger

# Pinned clock so the current-time anchor every send carries is predictable.
_NOW_MS = 1_700_000_000_000
_CLOCK = render_clock(now=format_absolute_time(_NOW_MS))


@pytest.fixture(autouse=True)
def _pinned_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Freeze the time the runtime stamps onto each outgoing input."""
    monkeypatch.setattr("openjiuwen.agent_teams.external.member_runtime.get_current_time", lambda: _NOW_MS)


class _FakeEventCursor:
    """One closable queue-backed event cursor owned by the fake harness."""

    _END = object()

    def __init__(self) -> None:
        self._queue: asyncio.Queue[Any] = asyncio.Queue()
        self._finished = False
        self.close_calls = 0

    def __aiter__(self) -> "_FakeEventCursor":
        return self

    async def __anext__(self) -> HarnessEvent:
        value = await self._queue.get()
        if value is self._END:
            raise StopAsyncIteration
        return value

    async def put(self, event: HarnessEvent) -> None:
        await self._queue.put(event)

    async def finish(self) -> None:
        if self._finished:
            return
        self._finished = True
        await self._queue.put(self._END)

    async def aclose(self) -> None:
        self.close_calls += 1
        await self.finish()


class _FakeHarness:
    """Protocol-conforming harness with deterministic command/event recording."""

    def __init__(
        self,
        *,
        capabilities: frozenset[HarnessCapability] = frozenset(),
        state: HarnessState = HarnessState.IDLE,
    ) -> None:
        self._card = HarnessCard(
            name="fake",
            implementation_version="1.0",
            capabilities=capabilities,
        )
        self._state = state
        self._session_id: str | None = None
        self._cursor = _FakeEventCursor()
        self._sequence = 0
        self.start_contexts: list[HarnessContext] = []
        self.stop_calls = 0
        self.events_calls = 0
        self.send_calls: list[tuple[HarnessInput, DeliveryMode]] = []
        self.abort_calls: list[AbortMode] = []
        self.pause_calls = 0
        self.resume_calls: list[HarnessInput | None] = []
        self.fail_first_steer_after_terminal = False

    @property
    def card(self) -> HarnessCard:
        return self._card

    @property
    def state(self) -> HarnessState:
        return self._state

    @state.setter
    def state(self, value: HarnessState) -> None:
        self._state = value

    @property
    def provider_session_id(self) -> str | None:
        return self._session_id

    @property
    def event_buffer_config(self) -> EventBufferConfig:
        return EventBufferConfig(capacity=16)

    async def start(self, context: HarnessContext) -> None:
        if self._cursor._finished:
            self._cursor = _FakeEventCursor()
        self.start_contexts.append(context)
        self._session_id = "provider-session"
        self._state = HarnessState.IDLE

    async def stop(self) -> None:
        self.stop_calls += 1
        self._state = HarnessState.TERMINATED
        await self._cursor.finish()

    def events(self) -> _FakeEventCursor:
        self.events_calls += 1
        return self._cursor

    def turn_events(self, turn_id: str | None = None) -> _FakeEventCursor:
        _ = turn_id
        return self.events()

    async def send(
        self,
        content: HarnessInput,
        *,
        mode: DeliveryMode = DeliveryMode.AUTO,
    ) -> SendReceipt:
        self.send_calls.append((content, mode))
        if self.fail_first_steer_after_terminal and len(self.send_calls) == 1 and mode is DeliveryMode.STEER:
            self._state = HarnessState.IDLE
            raise HarnessStateError("turn completed before steer acceptance")
        return SendReceipt(
            message_id=f"message-{len(self.send_calls)}",
            turn_id="turn-1",
            accepted_mode=mode,
        )

    async def abort(self, *, mode: AbortMode = AbortMode.GRACEFUL) -> None:
        self.abort_calls.append(mode)

    async def pause(self) -> None:
        self.pause_calls += 1

    async def resume(self, *, query: HarnessInput | None = None) -> None:
        self.resume_calls.append(query)

    async def export_checkpoint(self) -> None:
        return None

    async def emit(
        self,
        payload: Any,
        *,
        turn_id: str | None = None,
        item_id: str | None = None,
    ) -> None:
        event = HarnessEvent(
            sequence=self._sequence,
            timestamp=float(self._sequence),
            event=payload,
            host_session_id="team-session",
            agent_id="member-agent",
            provider_session_id=self._session_id,
            turn_id=turn_id,
            item_id=item_id,
        )
        self._sequence += 1
        await self._cursor.put(event)


class _FakeMemberSession:
    def __init__(self) -> None:
        self.pre_run_calls = 0
        self.post_run_calls = 0
        self.commit_calls = 0
        self.state: dict[str, Any] = {}

    async def pre_run(self) -> None:
        self.pre_run_calls += 1

    async def post_run(self) -> None:
        self.post_run_calls += 1

    def get_state(self, key: str) -> Any:
        return self.state.get(key)

    def update_state(self, data: dict[str, Any]) -> None:
        self.state.update(data)

    async def commit(self) -> None:
        self.commit_calls += 1


class _FakeTeamSession:
    def __init__(self) -> None:
        self.created: list[tuple[str, bool]] = []
        self.member_session = _FakeMemberSession()

    def create_agent_session(self, *, agent_id: str, share_stream_writer: bool) -> _FakeMemberSession:
        self.created.append((agent_id, share_stream_writer))
        return self.member_session


class _OneShotTeamContextTracker:
    """Return one announcement and hide it only after a successful commit."""

    def __init__(self, text: str = "<team-context>new roster</team-context>") -> None:
        self.text = text
        self.commits = 0

    async def pending_text(self, session: Any) -> str | None:
        _ = session
        return None if self.commits else self.text

    async def commit(self, session: Any) -> None:
        _ = session
        self.commits += 1


class _FakeToolGateway:
    """Minimal native tool gateway used to verify runtime binding."""

    async def definitions(self) -> tuple[Any, ...]:
        """Return no definitions for this binding-only test."""
        return ()

    async def invoke(self, invocation: Any) -> Any:
        """Reject invocation because this test only checks context wiring."""
        raise AssertionError(f"unexpected invocation: {invocation}")


def _context() -> HarnessContext:
    return HarnessContext(
        agent_name="worker",
        agent_id="member-agent",
        host_session_id="team-session",
        system_prompt="work carefully",
        metadata={"team_name": "team"},
    )


async def _all_outputs(runtime: ExternalHarnessMemberRuntime) -> list[Any]:
    return [chunk async for chunk in runtime.outputs()]


@pytest.mark.asyncio
@pytest.mark.level1
async def test_context_factory_start_stop_and_event_pump() -> None:
    harness = _FakeHarness()
    team_session = _FakeTeamSession()
    factory_calls: list[Any] = []

    async def context_factory(received_team_session: Any) -> HarnessContext:
        factory_calls.append(received_team_session)
        return _context()

    runtime = ExternalHarnessMemberRuntime(harness=harness, context=context_factory)
    await runtime.start(team_session=team_session)
    await harness.emit(
        OutputEvent(output_id="answer", kind=OutputKind.TEXT, content="ready", operation=OutputOperation.DELTA),
        turn_id="turn-1",
    )
    await runtime.stop()

    assert factory_calls == [team_session]
    assert len(harness.start_contexts) == 1
    started = harness.start_contexts[0]
    assert started.agent_name == "worker"
    assert started.agent_id == "member-agent"
    assert started.system_prompt == "work carefully"
    # The runtime installs the host services it owns: the IO adapter answers
    # user-input requests and the member session persists checkpoints.
    assert HostCapability.USER_INPUT in started.host_capabilities
    assert HostCapability.CHECKPOINT_SINK in started.host_capabilities
    assert started.interactions is not None
    assert started.checkpoint_sink is not None
    assert harness.events_calls == 1
    assert harness.stop_calls == 1
    assert harness._cursor.close_calls == 1
    assert team_session.created == [("member-agent", False)]
    assert team_session.member_session.pre_run_calls == 1
    assert team_session.member_session.post_run_calls == 1
    assert runtime.state is HarnessState.TERMINATED
    assert runtime.session_id == "provider-session"
    chunks = await _all_outputs(runtime)
    assert [(chunk.type, chunk.payload["content"]) for chunk in chunks] == [("llm_output", "ready")]


@pytest.mark.asyncio
@pytest.mark.level0
async def test_bound_native_tools_are_injected_into_start_context() -> None:
    harness = _FakeHarness()
    runtime = ExternalHarnessMemberRuntime(harness=harness, context=_context())
    tools = _FakeToolGateway()

    runtime.bind_tools(tools)
    await runtime.start()
    await runtime.stop()

    started = harness.start_contexts[0]
    assert started.tools is tools
    assert HostCapability.NATIVE_TOOL_GATEWAY in started.host_capabilities
    assert HostCapability.DYNAMIC_TOOL_CALL in started.host_capabilities


@pytest.mark.asyncio
@pytest.mark.level1
async def test_each_runtime_cycle_owns_and_finalizes_a_fresh_member_session() -> None:
    harness = _FakeHarness()
    runtime = ExternalHarnessMemberRuntime(harness=harness, context=_context())
    first_team_session = _FakeTeamSession()
    second_team_session = _FakeTeamSession()

    await runtime.start(team_session=first_team_session)
    await asyncio.gather(runtime.stop(), runtime.stop())
    await runtime.start(team_session=second_team_session)
    await runtime.stop()

    assert first_team_session.member_session.pre_run_calls == 1
    assert first_team_session.member_session.post_run_calls == 1
    assert second_team_session.member_session.pre_run_calls == 1
    assert second_team_session.member_session.post_run_calls == 1
    assert harness.stop_calls == 2


@pytest.mark.asyncio
@pytest.mark.level1
async def test_failed_harness_start_finalizes_the_member_session() -> None:
    class _FailingStartHarness(_FakeHarness):
        async def start(self, context: HarnessContext) -> None:
            _ = context
            raise RuntimeError("start failed")

    harness = _FailingStartHarness()
    team_session = _FakeTeamSession()
    runtime = ExternalHarnessMemberRuntime(harness=harness, context=_context())

    with pytest.raises(RuntimeError, match="start failed"):
        await runtime.start(team_session=team_session)

    assert harness.stop_calls == 1
    assert team_session.member_session.pre_run_calls == 1
    assert team_session.member_session.post_run_calls == 1


@pytest.mark.asyncio
@pytest.mark.level1
async def test_output_deltas_and_final_snapshot_are_not_duplicated() -> None:
    harness = _FakeHarness()
    runtime = ExternalHarnessMemberRuntime(harness=harness, context=_context())
    await runtime.start()

    await harness.emit(
        OutputEvent(output_id="answer", kind=OutputKind.TEXT, content="Hel", operation=OutputOperation.DELTA),
        turn_id="turn-1",
    )
    await harness.emit(
        OutputEvent(output_id="answer", kind=OutputKind.TEXT, content="lo", operation=OutputOperation.DELTA),
        turn_id="turn-1",
    )
    await harness.emit(
        OutputEvent(output_id="answer", kind=OutputKind.TEXT, content="Hello", operation=OutputOperation.FINAL),
        turn_id="turn-1",
    )
    await harness.emit(
        OutputEvent(
            output_id="reasoning",
            kind=OutputKind.TEXT,
            content="trace",
            operation=OutputOperation.FINAL,
            channel=OutputChannel.REASONING,
        ),
        turn_id="turn-1",
    )
    await runtime.stop()

    chunks = await _all_outputs(runtime)
    assert [chunk.type for chunk in chunks] == ["llm_output", "llm_output", "llm_reasoning"]
    assert [chunk.index for chunk in chunks] == [0, 1, 2]
    assert [chunk.payload["content"] for chunk in chunks] == ["Hel", "lo", "trace"]
    assert [chunk.payload["operation"] for chunk in chunks] == ["delta", "delta", "final"]


@pytest.mark.asyncio
@pytest.mark.level1
async def test_tool_lifecycle_projects_call_and_result() -> None:
    harness = _FakeHarness()
    runtime = ExternalHarnessMemberRuntime(harness=harness, context=_context())
    await runtime.start()

    await harness.emit(
        ItemLifecycleEvent(
            kind=ItemEventKind.STARTED,
            item_type="tool",
            data={"name": "search", "arguments": {"query": "weather"}},
        ),
        turn_id="turn-1",
        item_id="call-1",
    )
    await harness.emit(
        ItemLifecycleEvent(
            kind=ItemEventKind.COMPLETED,
            item_type="tool",
            data={"tool_name": "search", "result": {"temperature": 25}},
        ),
        turn_id="turn-1",
        item_id="call-1",
    )
    await runtime.stop()

    call, result = await _all_outputs(runtime)
    assert call.type == "tool_call"
    assert call.payload == {
        "name": "search",
        "arguments": '{"query":"weather"}',
        "tool_call_id": "call-1",
    }
    assert result.type == "tool_result"
    assert result.payload == {
        "tool_name": "search",
        "result": {"temperature": 25},
        "tool_call_id": "call-1",
    }


@pytest.mark.asyncio
@pytest.mark.level1
async def test_state_and_turn_events_reach_member_callbacks() -> None:
    harness = _FakeHarness()
    runtime = ExternalHarnessMemberRuntime(harness=harness, context=_context())
    state_events: list[tuple[HarnessState, HarnessState, str | None]] = []
    round_events: list[tuple[str, str | None, TurnResult | None]] = []
    round_finished = asyncio.Event()

    async def on_state(*, old: HarnessState, new: HarnessState, session_id: str | None) -> None:
        state_events.append((old, new, session_id))

    async def on_round(*, kind: str, round_id: str | None, result: TurnResult | None) -> None:
        round_events.append((kind, round_id, result))
        if kind == "finished":
            round_finished.set()

    await runtime.subscribe(on_state=on_state, on_round=on_round)
    await runtime.start()
    result = TurnResult(status=TurnStatus.COMPLETED, final_output="done")
    await harness.emit(StateChangedEvent(old=HarnessState.IDLE, new=HarnessState.RUNNING))
    await harness.emit(TurnLifecycleEvent(kind=TurnEventKind.STARTED), turn_id="turn-1")
    await harness.emit(TurnLifecycleEvent(kind=TurnEventKind.FINISHED, result=result), turn_id="turn-1")
    await asyncio.wait_for(round_finished.wait(), timeout=1)

    assert state_events == [(HarnessState.IDLE, HarnessState.RUNNING, "provider-session")]
    assert round_events == [
        ("started", "turn-1", None),
        ("finished", "turn-1", result),
    ]
    await runtime.stop()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_immediate_send_from_idle_uses_auto() -> None:
    harness = _FakeHarness(state=HarnessState.IDLE)
    runtime = ExternalHarnessMemberRuntime(harness=harness, context=_context())

    receipt = await runtime.send("start", immediate=True)

    assert harness.send_calls[0][0].content == f"{_CLOCK}\n\nstart"
    assert harness.send_calls[0][1] is DeliveryMode.AUTO
    assert receipt.accepted_mode is DeliveryMode.AUTO


@pytest.mark.asyncio
@pytest.mark.level1
async def test_immediate_send_while_running_uses_steer_when_supported() -> None:
    harness = _FakeHarness(
        state=HarnessState.RUNNING,
        capabilities=frozenset({HarnessCapability.STEER}),
    )
    runtime = ExternalHarnessMemberRuntime(harness=harness, context=_context())

    receipt = await runtime.send("redirect", immediate=True)

    assert harness.send_calls[0][1] is DeliveryMode.STEER
    assert receipt.accepted_mode is DeliveryMode.STEER


@pytest.mark.asyncio
@pytest.mark.level1
async def test_immediate_send_while_running_without_steer_becomes_follow_up() -> None:
    harness = _FakeHarness(state=HarnessState.RUNNING)
    runtime = ExternalHarnessMemberRuntime(harness=harness, context=_context())

    receipt = await runtime.send("next", immediate=True)

    assert harness.send_calls[0][1] is DeliveryMode.FOLLOW_UP
    assert receipt.accepted_mode is DeliveryMode.FOLLOW_UP


@pytest.mark.asyncio
@pytest.mark.level1
async def test_terminal_race_retries_rejected_steer_as_auto() -> None:
    harness = _FakeHarness(
        state=HarnessState.RUNNING,
        capabilities=frozenset({HarnessCapability.STEER}),
    )
    harness.fail_first_steer_after_terminal = True
    runtime = ExternalHarnessMemberRuntime(harness=harness, context=_context())

    receipt = await runtime.send("race", immediate=True)

    assert [mode for _content, mode in harness.send_calls] == [DeliveryMode.STEER, DeliveryMode.AUTO]
    assert receipt.accepted_mode is DeliveryMode.AUTO


@pytest.mark.asyncio
@pytest.mark.level1
async def test_unsupported_controls_raise_while_they_are_actionable() -> None:
    harness = _FakeHarness(state=HarnessState.RUNNING)
    runtime = ExternalHarnessMemberRuntime(harness=harness, context=_context())

    with pytest.raises(UnsupportedHarnessCapabilityError, match="graceful_abort"):
        await runtime.abort()
    with pytest.raises(UnsupportedHarnessCapabilityError, match="force_abort"):
        await runtime.abort(immediate=True)
    with pytest.raises(UnsupportedHarnessCapabilityError, match="pause/resume"):
        await runtime.pause()
    harness.state = HarnessState.PAUSED
    with pytest.raises(UnsupportedHarnessCapabilityError, match="pause/resume"):
        await runtime.resume()

    assert harness.abort_calls == []
    assert harness.pause_calls == 0
    assert harness.resume_calls == []


@pytest.mark.asyncio
@pytest.mark.level1
async def test_unsupported_force_abort_can_fall_back_to_stopping_the_harness() -> None:
    harness = _FakeHarness()
    runtime = ExternalHarnessMemberRuntime(
        harness=harness,
        context=_context(),
        stop_on_unsupported_force_abort=True,
    )
    await runtime.start()
    harness.state = HarnessState.RUNNING

    await runtime.abort(immediate=True)

    assert harness.stop_calls == 1
    assert harness.abort_calls == []
    assert harness.state is HarnessState.TERMINATED
    assert await _all_outputs(runtime) == []


@pytest.mark.asyncio
@pytest.mark.level1
async def test_team_context_announcement_is_committed_and_not_repeated() -> None:
    harness = _FakeHarness()
    tracker = _OneShotTeamContextTracker()
    runtime = ExternalHarnessMemberRuntime(
        harness=harness,
        context=_context(),
        team_context_tracker=tracker,
    )
    await runtime.start(team_session=_FakeTeamSession())

    await runtime.announce_team_context()
    await runtime.announce_team_context()

    assert [(content.content, mode) for content, mode in harness.send_calls] == [
        (tracker.text, DeliveryMode.AUTO),
    ]
    assert tracker.commits == 1
    await runtime.stop()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_concurrent_sends_deliver_pending_team_context_once() -> None:
    class _BlockingFirstSendHarness(_FakeHarness):
        def __init__(self) -> None:
            super().__init__()
            self.first_send_entered = asyncio.Event()
            self.release_first_send = asyncio.Event()
            self._blocked = False

        async def send(
            self,
            content: HarnessInput,
            *,
            mode: DeliveryMode = DeliveryMode.AUTO,
        ) -> SendReceipt:
            if not self._blocked:
                self._blocked = True
                self.first_send_entered.set()
                await self.release_first_send.wait()
            return await super().send(content, mode=mode)

    harness = _BlockingFirstSendHarness()
    tracker = _OneShotTeamContextTracker()
    runtime = ExternalHarnessMemberRuntime(
        harness=harness,
        context=_context(),
        team_context_tracker=tracker,
    )
    await runtime.start(team_session=_FakeTeamSession())

    first = asyncio.create_task(runtime.send("first"))
    await asyncio.wait_for(harness.first_send_entered.wait(), timeout=1)
    second = asyncio.create_task(runtime.send("second"))
    await asyncio.sleep(0)
    harness.release_first_send.set()
    await asyncio.gather(first, second)

    assert [content.content for content, _mode in harness.send_calls] == [
        f"{tracker.text}\n\n{_CLOCK}\n\nfirst",
        f"{_CLOCK}\n\nsecond",
    ]
    assert tracker.commits == 1
    await runtime.stop()


class _RecordingTrajectoryRecorder:
    """Capture what the runtime hands to a trajectory recorder, in order."""

    def __init__(self) -> None:
        from openjiuwen.harness.execution_subject import ExecutionSubject

        self.subject = ExecutionSubject(
            session_id="context-session",
            subject_id="external-member",
            display_name="external-member",
            kind="team_member",
        )
        self.calls: list[tuple[str, Any]] = []
        self.observed = asyncio.Event()

    def record_input(self, turn_id: str, text: str) -> None:
        self.calls.append(("input", (turn_id, text)))

    def record_turn_identity(self, protocol_turn_id: str, *, turn_id: str, turn_number: int) -> None:
        self.calls.append(("identity", (protocol_turn_id, turn_id, turn_number)))

    def observe(self, envelope: HarnessEvent) -> None:
        self.calls.append(("observe", type(envelope.event).__name__))
        if isinstance(envelope.event, TurnLifecycleEvent) and envelope.event.kind is TurnEventKind.FINISHED:
            self.observed.set()

    def close(self) -> None:
        self.calls.append(("close", None))


@pytest.mark.asyncio
@pytest.mark.level1
async def test_team_context_riding_along_is_recorded_as_its_own_input() -> None:
    """Both halves of one delivery are inputs the host sent."""
    harness = _FakeHarness()
    runtime = ExternalHarnessMemberRuntime(harness=harness, context=_context())
    recorder = _RecordingTrajectoryRecorder()
    runtime.bind_trajectory_recorder(recorder)  # type: ignore[arg-type]
    await runtime.start(team_session=_FakeTeamSession())

    pending = "<team-context>\nteam state\n</team-context>"

    async def _pending() -> str:
        return pending

    async def _commit() -> None:
        return None

    runtime._pending_team_context = _pending  # type: ignore[assignment]
    runtime._commit_team_context = _commit  # type: ignore[assignment]

    await runtime.send("review the parser")
    await runtime.stop()

    inputs = [call for call in recorder.calls if call[0] == "input"]
    logger.info("recorded inputs: {}", inputs)
    # A provider splits the delivery into a message per block, so each half
    # has to be stated on its own to match one; the message comes first so it
    # is what the turn reports as its input.
    assert inputs == [
        ("input", ("turn-1", "review the parser")),
        ("input", ("turn-1", _CLOCK)),
        ("input", ("turn-1", pending)),
    ]


@pytest.mark.asyncio
@pytest.mark.level1
async def test_trajectory_recorder_receives_inputs_member_turns_and_every_event() -> None:
    harness = _FakeHarness()
    runtime = ExternalHarnessMemberRuntime(harness=harness, context=_context())
    recorder = _RecordingTrajectoryRecorder()
    runtime.bind_trajectory_recorder(recorder)  # type: ignore[arg-type]
    team_session = _FakeTeamSession()
    await runtime.start(team_session=team_session)

    await runtime.send("list the files")
    await harness.emit(TurnLifecycleEvent(kind=TurnEventKind.STARTED), turn_id="turn-1")
    await harness.emit(
        ItemLifecycleEvent(kind=ItemEventKind.STARTED, item_type="tool", data={"name": "ls"}),
        turn_id="turn-1",
        item_id="call-1",
    )
    await harness.emit(
        TurnLifecycleEvent(kind=TurnEventKind.FINISHED, result=TurnResult(status=TurnStatus.COMPLETED)),
        turn_id="turn-1",
    )
    await asyncio.wait_for(recorder.observed.wait(), timeout=1)
    member_turn = team_session.member_session.state["trajectory_member_turn"]
    await runtime.stop()

    logger.info("recorder calls: {}", recorder.calls)
    assert HostCapability.MODEL_REQUEST_OBSERVATION in harness.start_contexts[0].host_capabilities
    assert recorder.calls == [
        ("input", ("turn-1", "list the files")),
        ("input", ("turn-1", _CLOCK)),
        ("identity", ("turn-1", member_turn["turn_id"], 1)),
        ("observe", "TurnLifecycleEvent"),
        ("observe", "ItemLifecycleEvent"),
        ("observe", "TurnLifecycleEvent"),
        ("close", None),
    ]


@pytest.mark.asyncio
@pytest.mark.level1
async def test_runtime_without_recorder_does_not_request_model_observation() -> None:
    harness = _FakeHarness()
    runtime = ExternalHarnessMemberRuntime(harness=harness, context=_context())
    await runtime.start()
    await runtime.stop()

    assert HostCapability.MODEL_REQUEST_OBSERVATION not in harness.start_contexts[0].host_capabilities


@pytest.mark.asyncio
async def test_external_window_survives_idle_and_is_released_after_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _FakeHarness()
    runtime = ExternalHarnessMemberRuntime(harness=harness, context=_context())
    recorder = _RecordingTrajectoryRecorder()
    original_observer = recorder.observe
    key = {"session_id": recorder.subject.session_id, "subject_id": recorder.subject.subject_id}
    idle = asyncio.Event()

    def observe(envelope: HarnessEvent) -> None:
        event = envelope.event
        if isinstance(event, TurnLifecycleEvent) and event.kind is TurnEventKind.STARTED:
            assert current_trajectory_execution() is not None
            assert advance_context_window(
                **key,
                window_id="external-window",
                messages=[{"message_id": "user", "origin": "external_user"}],
            ) is not None
        original_observer(envelope)

    async def on_state(new: HarnessState) -> None:
        if new is HarnessState.IDLE:
            idle.set()

    teardown_state = []

    async def capture_teardown_state() -> None:
        teardown_state.append((("close", None) in recorder.calls, current_context_window_messages(**key)))

    monkeypatch.setattr(recorder, "observe", observe)
    runtime.add_teardown_hook(capture_teardown_state)
    runtime.bind_trajectory_recorder(recorder)  # type: ignore[arg-type]
    try:
        await runtime.start(team_session=_FakeTeamSession())
        await runtime.subscribe(on_state=on_state)
        await harness.emit(TurnLifecycleEvent(kind=TurnEventKind.STARTED), turn_id="turn-1")
        await harness.emit(StateChangedEvent(old=HarnessState.RUNNING, new=HarnessState.IDLE))
        await asyncio.wait_for(idle.wait(), timeout=1)
        assert current_context_window_messages(**key) is not None
        await runtime.stop()
        assert teardown_state == [(True, [{"message_id": "user", "origin": "external_user"}])]
        assert current_context_window_messages(**key) is None
    finally:
        await runtime.stop()
        finish_trajectory_execution(begin_trajectory_execution(**key))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", ["provider_error", "provider_error_after_exit", "provider_cancelled", "pump_wait_cancelled"],
)
async def test_external_stop_failure_preserves_cleanup_and_allows_trajectory_recovery(
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    harness = _FakeHarness()
    runtime = ExternalHarnessMemberRuntime(harness=harness, context=_context())
    recorder = _RecordingTrajectoryRecorder()
    key = {"session_id": recorder.subject.session_id, "subject_id": recorder.subject.subject_id}
    window_written = asyncio.Event()
    pump_blocked = asyncio.Event()
    resume_pump = asyncio.Event()
    provider_stop_entered = asyncio.Event()
    provider_stopped = asyncio.Event()
    teardown = asyncio.Event()
    provider_stop = harness.stop
    record_event = runtime._record_event
    provider_stop_calls = 0

    async def stop_provider() -> None:
        nonlocal provider_stop_calls
        provider_stop_calls += 1
        first_attempt = provider_stop_calls == 1
        provider_stop_entered.set()
        if first_attempt and failure == "provider_error":
            raise RuntimeError("provider stop failed")
        if first_attempt and failure == "provider_cancelled":
            await provider_stopped.wait()
        await provider_stop()
        provider_stopped.set()
        if first_attempt and failure == "provider_error_after_exit":
            raise RuntimeError("provider stop failed")

    async def record(envelope: HarnessEvent) -> None:
        if isinstance(envelope.event, TurnLifecycleEvent) and envelope.event.kind is TurnEventKind.STARTED:
            assert advance_context_window(
                **key,
                window_id="external-stop-retry",
                messages=[{"message_id": "user", "origin": "harness_internal"}],
            ) is not None
            window_written.set()
            if failure == "pump_wait_cancelled":
                pump_blocked.set()
                await resume_pump.wait()
        await record_event(envelope)

    async def teardown_hook() -> None:
        teardown.set()

    monkeypatch.setattr(harness, "stop", stop_provider)
    monkeypatch.setattr(runtime, "_record_event", record)
    runtime.add_teardown_hook(teardown_hook)
    runtime.bind_trajectory_recorder(recorder)  # type: ignore[arg-type]
    await runtime.start(team_session=_FakeTeamSession())
    execution = runtime._trajectory_execution
    pump = runtime._adapter._event_task
    assert execution is not None and pump is not None
    try:
        await harness.emit(TurnLifecycleEvent(kind=TurnEventKind.STARTED), turn_id="turn-1")
        await asyncio.wait_for(window_written.wait(), timeout=2)
        if failure in ("provider_error", "provider_error_after_exit"):
            with pytest.raises(RuntimeError, match="provider stop failed"):
                await runtime.stop()
            if failure == "provider_error_after_exit":
                done, _ = await asyncio.wait((pump,), timeout=2)
                assert done
        else:
            if failure == "pump_wait_cancelled":
                await asyncio.wait_for(pump_blocked.wait(), timeout=2)
            task = asyncio.create_task(runtime.stop())
            ready = provider_stopped if failure == "pump_wait_cancelled" else provider_stop_entered
            await asyncio.wait_for(ready.wait(), timeout=2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        pump_cancelled = failure == "pump_wait_cancelled"
        assert pump.cancelled() == pump_cancelled
        if pump_cancelled:
            assert runtime._trajectory_execution is None
            assert current_context_window_messages(**key) is None
        else:
            assert runtime._trajectory_execution is execution
            assert current_context_window_messages(**key) is not None
        assert teardown.is_set()
        assert runtime._member_session is None
        with pytest.raises(HarnessStateError, match="not finished stopping"):
            await runtime.start(team_session=_FakeTeamSession())

        await asyncio.wait_for(runtime.stop(), timeout=2)
        await asyncio.wait_for(runtime.dispose(), timeout=2)
        assert pump.done()
        assert runtime._trajectory_execution is None
        assert current_context_window_messages(**key) is None
        assert provider_stop_calls == (1 if pump_cancelled else 2)
        assert recorder.calls.count(("close", None)) == 1
    finally:
        resume_pump.set()
        await asyncio.wait_for(runtime.stop(), timeout=2)
        finish_trajectory_execution(execution)


@pytest.mark.level1
def test_runtime_satisfies_member_and_team_context_protocols() -> None:
    harness = _FakeHarness()
    runtime = ExternalHarnessMemberRuntime(harness=harness, context=_context())

    assert isinstance(harness, HarnessProtocol)
    assert isinstance(runtime, MemberRuntime)
    assert isinstance(runtime, TeamContextAwareRuntime)


def test_bind_harness_trajectory_recorder_uses_host_identity_and_backend(monkeypatch):
    recorder = object()
    create_calls: list[dict] = []
    bound: list = []

    def _create(cls, **kwargs):
        create_calls.append(kwargs)
        return recorder

    monkeypatch.setattr(HarnessTrajectoryRecorder, "create", classmethod(_create))
    runtime = SimpleNamespace(provider_name="codex", bind_trajectory_recorder=bound.append)
    subject = team_member_execution_subject(
        session_id="team-session",
        team_name="review-team",
        member_name="wf-review-7",
        display_name="Reviewer",
    )

    _bind_harness_trajectory_recorder(
        runtime,
        subject=subject,
        team_name="review-team",
        member_name="wf-review-7",
    )

    assert bound == [recorder]
    assert create_calls == [
        {
            "subject": subject,
            "agent_name": "Reviewer",
            "agent_mode": "team",
            "attributes": {
                AT_TEAM_NAME: "review-team",
                AT_MEMBER_NAME: "wf-review-7",
                "agentteam.backend": "codex",
            },
        }
    ]


def test_bind_harness_trajectory_recorder_skips_missing_session(monkeypatch):
    create_calls: list = []
    bound: list = []

    def _create(cls, **kwargs):
        create_calls.append(kwargs)
        return object()

    monkeypatch.setattr(HarnessTrajectoryRecorder, "create", classmethod(_create))
    runtime = SimpleNamespace(provider_name="codex", bind_trajectory_recorder=bound.append)

    _bind_harness_trajectory_recorder(
        runtime,
        subject=SimpleNamespace(session_id="", display_name="reviewer"),
        team_name="review-team",
        member_name="wf-review-7",
    )

    assert create_calls == []
    assert bound == []


def test_bind_harness_trajectory_recorder_binds_none_when_observability_is_off(monkeypatch):
    bound: list = []
    monkeypatch.setattr(
        HarnessTrajectoryRecorder,
        "create",
        classmethod(lambda cls, **kwargs: None),
    )
    runtime = SimpleNamespace(provider_name="codex", bind_trajectory_recorder=bound.append)
    subject = team_member_execution_subject(
        session_id="team-session",
        team_name="review-team",
        member_name="wf-review-7",
        display_name="Reviewer",
    )

    _bind_harness_trajectory_recorder(
        runtime,
        subject=subject,
        team_name="review-team",
        member_name="wf-review-7",
    )

    assert bound == [None]


def _auth_fallback_request() -> ProviderInteractionRequest:
    return ProviderInteractionRequest(
        request_id="fallback-1",
        provider="fake",
        request_type="auth_fallback",
        schema_version="1",
        payload={"model": "alt"},
    )


@pytest.mark.asyncio
@pytest.mark.level1
async def test_auth_fallback_is_ratified_only_when_promotion_persists() -> None:
    harness = _FakeHarness()
    outcomes: list[bool] = [True, False]

    async def promote() -> bool:
        return outcomes.pop(0)

    runtime = ExternalHarnessMemberRuntime(harness=harness, context=_context())
    runtime.bind_fallback_promotion(promote)
    await runtime.start(team_session=_FakeTeamSession())
    interactions = harness.start_contexts[0].interactions
    assert interactions is not None
    assert HostCapability.PROVIDER_INTERACTION in harness.start_contexts[0].host_capabilities

    persisted = await interactions.handle(_auth_fallback_request())
    assert persisted.status is InteractionResponseStatus.COMPLETED
    rejected = await interactions.handle(_auth_fallback_request())
    assert rejected.status is InteractionResponseStatus.DECLINED
    unknown = await interactions.handle(
        ProviderInteractionRequest(
            request_id="x",
            provider="fake",
            request_type="other",
            schema_version="1",
            payload={},
        )
    )
    assert unknown.status is InteractionResponseStatus.DECLINED
    await runtime.stop()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_auth_fallback_is_ratified_without_a_promotion_hook_and_declined_on_errors() -> None:
    harness = _FakeHarness()
    runtime = ExternalHarnessMemberRuntime(harness=harness, context=_context())
    await runtime.start(team_session=_FakeTeamSession())
    interactions = harness.start_contexts[0].interactions
    assert interactions is not None
    accepted = await interactions.handle(_auth_fallback_request())
    assert accepted.status is InteractionResponseStatus.COMPLETED
    await runtime.stop()

    async def broken() -> bool:
        raise RuntimeError("db down")

    broken_harness = _FakeHarness()
    failing = ExternalHarnessMemberRuntime(harness=broken_harness, context=_context())
    failing.bind_fallback_promotion(broken)
    await failing.start(team_session=_FakeTeamSession())
    declined = await broken_harness.start_contexts[0].interactions.handle(_auth_fallback_request())
    assert declined.status is InteractionResponseStatus.DECLINED
    await failing.stop()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_resume_without_a_saved_checkpoint_starts_a_new_session() -> None:
    """A member that never checkpointed has no resumable target; recovery starts fresh.

    Failing the member outright instead would strand a recoverable roster entry
    on nothing more than a missing checkpoint.
    """
    harness = _FakeHarness()
    runtime = ExternalHarnessMemberRuntime(harness=harness, context=_context(), resume_external_backend=True)
    await runtime.start(team_session=_FakeTeamSession())
    started = harness.start_contexts[0]
    assert started.checkpoint is None
    assert started.resume_policy is not ResumePolicy.REQUIRE_RESUME
    await runtime.stop()
    logger.info("resume without a checkpoint starts a new session")


@pytest.mark.asyncio
@pytest.mark.level1
async def test_require_checkpoint_rejects_resume_without_a_pointer() -> None:
    """A cold resume that finds no saved session pointer must fail loudly, not start fresh."""
    from openjiuwen.harness_protocol import HarnessProtocolError

    harness = _FakeHarness()
    runtime = ExternalHarnessMemberRuntime(
        harness=harness,
        context=_context(),
        resume_external_backend=True,
        require_checkpoint=True,
    )
    with pytest.raises(HarnessProtocolError):
        await runtime.start(team_session=_FakeTeamSession())
    assert harness.start_contexts == []
    await runtime.stop()  # must not raise; runtime was never started


@pytest.mark.asyncio
@pytest.mark.level1
async def test_require_checkpoint_resumes_when_a_pointer_exists() -> None:
    """With a stored pointer the strict flag behaves exactly like resume_external_backend."""
    harness = _FakeHarness()
    team_session = _FakeTeamSession()
    team_session.member_session.state["external_runtime"] = {
        "backend": "fake",
        "checkpoint": {
            "provider": "fake", "schema_version": "1", "agent_id": "member-agent",
            "host_session_id": "team-session", "checkpoint_id": "cp-1", "sequence": 1,
            "data": {"session_id": "provider-session"}, "provider_session_id": "provider-session",
            "revision": None,
        },
    }
    runtime = ExternalHarnessMemberRuntime(
        harness=harness, context=_context(), resume_external_backend=True, require_checkpoint=True,
    )
    await runtime.start(team_session=team_session)
    await runtime.stop()
    assert harness.start_contexts[0].resume_policy is ResumePolicy.REQUIRE_RESUME


@pytest.mark.asyncio
@pytest.mark.level1
async def test_reported_model_tracks_cli_model_events() -> None:
    """The model the CLI reports (``session/model_changed``) surfaces on the runtime."""
    harness = _FakeHarness()
    runtime = ExternalHarnessMemberRuntime(harness=harness, context=_context(), agent_kind="claude")
    runtime.bind_reliability_context(
        session_id="s1",
        team_backend=None,
        leader_name="leader",
        update_status_cb=lambda status: None,
        messager=None,
    )
    await runtime.start(team_session=_FakeTeamSession())
    await harness.emit(
        ProviderEvent(
            provider="claude",
            event_type="session/model_changed",
            schema_version="1",
            payload={"model": "GLM-5.3"},
        )
    )
    await runtime.stop()
    assert runtime.reported_model == "GLM-5.3"


# ---------------------------------------------------------------------------
# live activity: external harness tool events -> AGENT_ACTIVITY (Task 3)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.level1
async def test_bound_activity_sink_maps_claude_tool_pair() -> None:
    """A Claude-style tool_use/tool_result pair becomes a truncated AGENT_ACTIVITY pair."""
    from openjiuwen.agent_teams.workflow.engine.progress import ProgressKind

    harness = _FakeHarness()
    runtime = ExternalHarnessMemberRuntime(harness=harness, context=_context())
    received: list = []
    pair_seen = asyncio.Event()

    def sink(event: Any) -> None:
        received.append(event)
        if len(received) == 2:
            pair_seen.set()

    runtime.bind_activity_sink(
        sink,
        agent_id="main/call:7",
        phase="review",
        label="coder",
        correlation_id="review:coder:0",
    )
    await runtime.start()

    await harness.emit(
        ItemLifecycleEvent(
            kind=ItemEventKind.STARTED,
            item_type="tool",
            data={"name": "Write", "arguments": {"path": "a.txt", "content": "x" * 600}},
        ),
        turn_id="turn-1",
        item_id="toolu_1",
    )
    await harness.emit(
        ItemLifecycleEvent(
            kind=ItemEventKind.COMPLETED,
            item_type="tool",
            data={"tool_name": "Write", "result": {"ok": True}},
        ),
        turn_id="turn-1",
        item_id="toolu_1",
    )
    await asyncio.wait_for(pair_seen.wait(), timeout=1)
    await runtime.stop()

    call, result = received
    assert [e.kind for e in received] == [ProgressKind.AGENT_ACTIVITY, ProgressKind.AGENT_ACTIVITY]
    assert call.activity_type == "tool_call"
    assert result.activity_type == "tool_result"
    assert call.tool_call_id == result.tool_call_id == "toolu_1"
    assert call.tool_name == result.tool_name == "Write"
    expected_args = json.dumps({"path": "a.txt", "content": "x" * 600}, ensure_ascii=False, separators=(",", ":"))
    # Full arguments pass through — the member call list shows the same
    # complete payload a real teammate's tool_call frame carries.
    assert call.content == expected_args
    assert result.content == '{"ok":true}'
    assert call.message == "tool: Write"
    # The bind-time identity rides every event.
    assert all(e.agent_id == "main/call:7" for e in received)
    assert all(e.phase == "review" and e.label == "coder" for e in received)
    assert all(e.correlation_id == "review:coder:0" for e in received)


@pytest.mark.asyncio
@pytest.mark.level1
async def test_bound_activity_sink_maps_codex_item_pair() -> None:
    """A Codex-style item/started + item/completed pair maps onto one activity pair."""
    harness = _FakeHarness()
    runtime = ExternalHarnessMemberRuntime(harness=harness, context=_context())
    received: list = []
    pair_seen = asyncio.Event()

    def sink(event: Any) -> None:
        received.append(event)
        if len(received) == 2:
            pair_seen.set()

    runtime.bind_activity_sink(sink, agent_id="main/call:8", phase="build", label="sheller")
    await runtime.start()

    await harness.emit(
        ItemLifecycleEvent(
            kind=ItemEventKind.STARTED,
            item_type="tool",
            data={"name": "shell", "arguments": {"command": "ls", "cwd": "/tmp"}, "item_type": "commandExecution"},
        ),
        turn_id="turn-1",
        item_id="item_1",
    )
    await harness.emit(
        ItemLifecycleEvent(
            kind=ItemEventKind.COMPLETED,
            item_type="tool",
            data={
                "tool_name": "shell",
                "result": "a.txt\nb.txt",
                "item_type": "commandExecution",
                "status": "completed",
            },
        ),
        turn_id="turn-1",
        item_id="item_1",
    )
    await asyncio.wait_for(pair_seen.wait(), timeout=1)
    await runtime.stop()

    call, result = received
    assert call.activity_type == "tool_call"
    assert result.activity_type == "tool_result"
    assert call.tool_call_id == result.tool_call_id == "item_1"
    assert call.tool_name == result.tool_name == "shell"
    assert call.content == '{"command":"ls","cwd":"/tmp"}'
    assert result.content == "a.txt\nb.txt"


@pytest.mark.asyncio
@pytest.mark.level1
async def test_activity_sink_drops_idless_and_unparsable_tool_events() -> None:
    """Tool events without a pair id, or an unmapped kind, are dropped and never raise."""
    harness = _FakeHarness()
    runtime = ExternalHarnessMemberRuntime(harness=harness, context=_context())
    received: list = []
    finished = asyncio.Event()

    async def on_round(*, kind: str, round_id: str | None, result: Any) -> None:
        if kind == "finished":
            finished.set()

    runtime.bind_activity_sink(received.append, agent_id="main/call:1", phase="p", label="l")
    await runtime.subscribe(on_round=on_round)
    await runtime.start()

    await harness.emit(
        ItemLifecycleEvent(kind=ItemEventKind.STARTED, item_type="tool", data={"name": "Write"}),
        turn_id="turn-1",
        item_id=None,
    )
    await harness.emit(
        ItemLifecycleEvent(kind=ItemEventKind.UPDATED, item_type="tool", data={"name": "Write"}),
        turn_id="turn-1",
        item_id="toolu_2",
    )
    await harness.emit(
        ItemLifecycleEvent(kind=ItemEventKind.STARTED, item_type="tool", data={"arguments": "{}"}),
        turn_id="turn-1",
        item_id="toolu_3",
    )
    await harness.emit(
        ItemLifecycleEvent(kind=ItemEventKind.COMPLETED, item_type="agentMessage", data={"text": "hi"}),
        turn_id="turn-1",
        item_id="msg_1",
    )
    await harness.emit(
        TurnLifecycleEvent(kind=TurnEventKind.FINISHED, result=TurnResult(status=TurnStatus.COMPLETED)),
        turn_id="turn-1",
    )
    await asyncio.wait_for(finished.wait(), timeout=1)
    await runtime.stop()

    assert received == []




class _OneShotNoticeTracker:
    """A task notice tracker with one notice to give, claimed at most once."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.claimed = False
        self.released = 0
        self.persists = 0

    async def claim(self, session: Any) -> ClaimedNotice | None:
        if self.claimed or session is None:
            return None
        self.claimed = True
        return ClaimedNotice(text=self.text, entries=("t1",))

    def release(self, notice: ClaimedNotice) -> None:
        _ = notice
        self.claimed = False
        self.released += 1

    async def persist(self, session: Any) -> None:
        _ = session
        self.persists += 1

    async def announce(self, session: Any, send: Any) -> bool:
        notice = await self.claim(session)
        if notice is None:
            return False
        try:
            await send(notice.text)
        except BaseException:
            self.release(notice)
            raise
        await self.persist(session)
        return True


@pytest.mark.asyncio
@pytest.mark.level1
async def test_review_pass_notice_rides_once_and_is_recorded_as_its_own_input() -> None:
    """F_119: the outcome tracker's notice joins the next send, claimed once."""
    harness = _FakeHarness()
    runtime = ExternalHarnessMemberRuntime(harness=harness, context=_context())
    recorder = _RecordingTrajectoryRecorder()
    runtime.bind_trajectory_recorder(recorder)  # type: ignore[arg-type]
    notice = '<team-event kind="task-verified">\ndone\n</team-event>'
    tracker = _OneShotNoticeTracker(notice)
    runtime.bind_task_outcome_tracker(tracker)  # type: ignore[arg-type]
    await runtime.start(team_session=_FakeTeamSession())

    await runtime.send("next task")
    await runtime.send("another")
    await runtime.stop()

    inputs = [call for call in recorder.calls if call[0] == "input"]
    assert inputs[0] == ("input", ("turn-1", "next task"))
    assert ("input", ("turn-1", notice)) in inputs
    assert sum(1 for call in inputs if call[1][1] == notice) == 1
    assert tracker.persists == 1


@pytest.mark.asyncio
@pytest.mark.level1
async def test_task_edit_announcement_is_sent_on_its_own_and_once() -> None:
    """F_129: TASK_UPDATED makes the runtime send the tracker's notice now, as a steer."""
    harness = _FakeHarness()
    runtime = ExternalHarnessMemberRuntime(harness=harness, context=_context())
    notice = '<team-event kind="task-revised">\nt1 r0 → r1\n</team-event>'
    runtime.bind_task_outcome_tracker(_OneShotNoticeTracker(notice))  # type: ignore[arg-type]
    await runtime.start(team_session=_FakeTeamSession())

    await runtime.announce_task_revisions()
    await runtime.announce_task_revisions()
    await runtime.stop()

    assert len(harness.send_calls) == 1
    assert "t1 r0 → r1" in json.dumps(harness.send_calls[0][0].content, ensure_ascii=False)


@pytest.mark.asyncio
@pytest.mark.level1
async def test_a_failure_after_delivery_keeps_the_claim() -> None:
    """Only the delivery itself gives the claim back; recording the input happens after."""
    harness = _FakeHarness()
    runtime = ExternalHarnessMemberRuntime(harness=harness, context=_context())
    tracker = _OneShotNoticeTracker('<team-event kind="task-revised">\nt1\n</team-event>')
    runtime.bind_task_outcome_tracker(tracker)  # type: ignore[arg-type]
    await runtime.start(team_session=_FakeTeamSession())

    def _broken_record(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("recorder down")

    runtime._record_input = _broken_record  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        await runtime.announce_task_revisions()
    await runtime.stop()

    assert len(harness.send_calls) == 1
    assert tracker.released == 0 and tracker.claimed


@pytest.mark.asyncio
@pytest.mark.level1
async def test_a_delivered_notice_is_recorded_even_if_announce_fails_after() -> None:
    harness = _FakeHarness()
    runtime = ExternalHarnessMemberRuntime(harness=harness, context=_context())
    recorder = _RecordingTrajectoryRecorder()
    runtime.bind_trajectory_recorder(recorder)  # type: ignore[arg-type]
    notice = '<team-event kind="task-revised">\nt1\n</team-event>'

    class _PersistFails(_OneShotNoticeTracker):
        async def persist(self, session: Any) -> None:
            raise RuntimeError("state unreadable")

    runtime.bind_task_outcome_tracker(_PersistFails(notice))  # type: ignore[arg-type]
    await runtime.start(team_session=_FakeTeamSession())

    with pytest.raises(RuntimeError):
        await runtime.announce_task_revisions()
    await runtime.stop()

    assert ("input", ("turn-1", notice)) in [call for call in recorder.calls if call[0] == "input"]


@pytest.mark.asyncio
@pytest.mark.level1
async def test_a_failed_send_gives_the_notice_back() -> None:
    harness = _FakeHarness()
    runtime = ExternalHarnessMemberRuntime(harness=harness, context=_context())
    tracker = _OneShotNoticeTracker('<team-event kind="task-revised">\nt1\n</team-event>')
    runtime.bind_task_outcome_tracker(tracker)  # type: ignore[arg-type]
    await runtime.start(team_session=_FakeTeamSession())

    async def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("provider down")

    harness.send = _boom  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        await runtime.send("next task")
    await runtime.stop()

    assert tracker.released == 1 and not tracker.claimed


@pytest.mark.asyncio
@pytest.mark.level1
async def test_pause_ends_the_turn_gracefully_when_the_provider_cannot_pause() -> None:
    harness = _FakeHarness(
        capabilities=frozenset({HarnessCapability.GRACEFUL_ABORT}),
        state=HarnessState.RUNNING,
    )
    runtime = ExternalHarnessMemberRuntime(harness=harness, context=_context())

    await runtime.pause()

    assert harness.abort_calls == [AbortMode.GRACEFUL]
    assert harness.pause_calls == 0


@pytest.mark.asyncio
@pytest.mark.level1
async def test_pause_is_a_no_op_for_an_idle_provider_that_cannot_pause() -> None:
    harness = _FakeHarness(capabilities=frozenset({HarnessCapability.GRACEFUL_ABORT}))
    runtime = ExternalHarnessMemberRuntime(harness=harness, context=_context())

    await runtime.pause()

    assert harness.abort_calls == []


@pytest.mark.asyncio
@pytest.mark.level1
async def test_startup_hook_sees_the_member_session_before_the_context_is_resolved() -> None:
    harness = _FakeHarness()
    team_session = _FakeTeamSession()
    order: list[str] = []
    runtime: ExternalHarnessMemberRuntime

    async def context_factory(session: Any) -> HarnessContext:
        order.append("context")
        return _context()

    async def hook(session: Any) -> None:
        assert session is team_session
        order.append(f"hook:checkpoint={runtime.has_stored_checkpoint()}")

    runtime = ExternalHarnessMemberRuntime(
        harness=harness,
        context=context_factory,
        member_agent_id="member-agent",
    )
    runtime.add_startup_hook(hook)

    await runtime.start(team_session=team_session)
    await runtime.stop()

    assert order == ["hook:checkpoint=False", "context"]
    assert team_session.created == [("member-agent", False)]


@pytest.mark.asyncio
@pytest.mark.level0
async def test_bound_execution_environment_reaches_each_provider_start() -> None:
    """Policy overrides win over the context env and are re-read on every start."""
    harness = _FakeHarness()
    base = dataclasses.replace(_context(), env={"KEEP": "1", "GIT_AUTHOR_NAME": "host"})
    runtime = ExternalHarnessMemberRuntime(harness=harness, context=base)
    identities = iter(["alice", "bob"])

    async def resolve() -> ExecutionEnvironment:
        name = next(identities)
        return ExecutionEnvironment(values={"DEFAULT": "d"}, overrides={"GIT_AUTHOR_NAME": name})

    runtime.bind_execution_environment(resolve)
    await runtime.start()
    await runtime.stop()
    await runtime.start()
    await runtime.stop()

    first, second = (dict(context.env) for context in harness.start_contexts)
    assert first == {"DEFAULT": "d", "KEEP": "1", "GIT_AUTHOR_NAME": "alice"}
    assert second["GIT_AUTHOR_NAME"] == "bob"


@pytest.mark.asyncio
@pytest.mark.level1
async def test_execution_environment_removals_cannot_reach_the_provider() -> None:
    """A null value has no provider env form, so it is left out of the start env."""
    harness = _FakeHarness()
    runtime = ExternalHarnessMemberRuntime(harness=harness, context=_context())

    async def resolve() -> ExecutionEnvironment:
        return ExecutionEnvironment(values={"DROP": None, "SET": "v"})

    runtime.bind_execution_environment(resolve)
    await runtime.start()
    await runtime.stop()

    assert dict(harness.start_contexts[0].env) == {"SET": "v"}


@pytest.mark.asyncio
@pytest.mark.level1
async def test_failed_execution_environment_does_not_start_the_provider() -> None:
    """A policy that cannot be resolved fails closed, like a native tool call."""
    harness = _FakeHarness()
    team_session = _FakeTeamSession()
    runtime = ExternalHarnessMemberRuntime(harness=harness, context=_context())

    async def resolve() -> ExecutionEnvironment:
        raise RuntimeError("settings not initialized")

    runtime.bind_execution_environment(resolve)
    with pytest.raises(RuntimeError, match="settings not initialized"):
        await runtime.start(team_session=team_session)

    assert harness.start_contexts == []
    assert team_session.member_session.post_run_calls == 1


@pytest.mark.asyncio
@pytest.mark.level1
async def test_reset_tool_bindings_drops_what_the_previous_cycle_bound() -> None:
    harness = _FakeHarness()
    runtime = ExternalHarnessMemberRuntime(harness=harness, context=_context())
    runtime.bind_tools(_FakeToolGateway())

    runtime.reset_tool_bindings()
    await runtime.start()
    await runtime.stop()

    assert harness.start_contexts[0].tools is None


async def _failed_turn_outputs(*, surface_turn_failures: bool) -> list[Any]:
    from openjiuwen.harness_protocol import TurnError

    harness = _FakeHarness()
    runtime = ExternalHarnessMemberRuntime(
        harness=harness,
        context=_context(),
        surface_turn_failures=surface_turn_failures,
    )
    await runtime.start()
    result = TurnResult(
        status=TurnStatus.FAILED,
        error=TurnError(message="model is not supported", code="other", category="sdk_error"),
    )
    await harness.emit(TurnLifecycleEvent(kind=TurnEventKind.FAILED, result=result), turn_id="turn-1")
    await runtime.stop()
    return await _all_outputs(runtime)


@pytest.mark.asyncio
@pytest.mark.level1
async def test_failed_turn_is_put_on_the_stream_when_nobody_else_is_told() -> None:
    chunks = await _failed_turn_outputs(surface_turn_failures=True)

    assert len(chunks) == 1
    assert chunks[0].payload.type == "task_failed"
    assert chunks[0].payload.data[0].text == "model is not supported"


@pytest.mark.asyncio
@pytest.mark.level1
async def test_failed_turn_stays_off_the_stream_by_default() -> None:
    assert await _failed_turn_outputs(surface_turn_failures=False) == []


async def _finished_turn_outputs(*, surface_turn_failures: bool, final_output: str | None) -> list[Any]:
    harness = _FakeHarness()
    runtime = ExternalHarnessMemberRuntime(
        harness=harness,
        context=_context(),
        surface_turn_failures=surface_turn_failures,
    )
    await runtime.start()
    result = TurnResult(status=TurnStatus.COMPLETED, final_output=final_output)
    await harness.emit(TurnLifecycleEvent(kind=TurnEventKind.FINISHED, result=result), turn_id="turn-1")
    await runtime.stop()
    return await _all_outputs(runtime)


@pytest.mark.asyncio
@pytest.mark.level1
async def test_finished_turn_ends_the_stream_with_its_answer_when_nobody_else_is_told() -> None:
    """A leader's reply is committed on the answer chunk a DeepAgent round ends with."""
    chunks = await _finished_turn_outputs(surface_turn_failures=True, final_output="Done.")

    assert [(chunk.type, chunk.payload) for chunk in chunks] == [
        ("answer", {"output": "Done.", "result_type": "answer"})
    ]


@pytest.mark.asyncio
@pytest.mark.level1
@pytest.mark.parametrize(("surface", "final_output"), [(False, "Done."), (True, None), (True, "")])
async def test_finished_turn_puts_no_answer_otherwise(surface: bool, final_output: str | None) -> None:
    assert await _finished_turn_outputs(surface_turn_failures=surface, final_output=final_output) == []
