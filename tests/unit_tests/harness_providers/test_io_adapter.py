# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Behavior tests for the protocol-to-DeepAgent input/output adapter."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from openjiuwen.core.common.constants.constant import INTERACTION
from openjiuwen.core.session.interaction.interactive_input import InteractiveInput
from openjiuwen.core.single_agent.interrupt import interrupt_answer
from openjiuwen.harness_protocol import (
    AbortMode,
    DeliveryMode,
    DynamicToolCallRequest,
    DynamicToolCallResponse,
    EventBufferConfig,
    HarnessCapability,
    HarnessCard,
    HarnessContext,
    HarnessEvent,
    HarnessInput,
    HarnessState,
    HostCapability,
    InteractionResponseStatus,
    ItemEventKind,
    ItemLifecycleEvent,
    OutputChannel,
    OutputEvent,
    OutputKind,
    OutputOperation,
    ProviderInteractionRequest,
    ProviderInteractionResponse,
    SendReceipt,
    ToolApprovalDecision,
    ToolApprovalRequest,
    ToolApprovalResponse,
    ToolDefinition,
    ToolExecutionResult,
    ToolInvocation,
    TurnError,
    TurnEventKind,
    TurnLifecycleEvent,
    TurnResult,
    TurnStatus,
    TurnTermination,
    TurnTerminationKind,
    UnsupportedHarnessCapabilityError,
    UserInputRequest,
)
from openjiuwen.harness_providers.io_adapter import (
    INTERACTIVE_INPUT_KIND,
    TURN_LIFECYCLE,
    HarnessIOAdapter,
    _response_for,
)
from tests.test_logger import logger


class _Cursor:
    _END = object()

    def __init__(self) -> None:
        self._queue: asyncio.Queue[Any] = asyncio.Queue()
        self.closed = 0

    def __aiter__(self) -> "_Cursor":
        return self

    async def __anext__(self) -> HarnessEvent:
        item = await self._queue.get()
        if item is self._END:
            raise StopAsyncIteration
        return item

    async def put(self, event: HarnessEvent) -> None:
        await self._queue.put(event)

    async def finish(self) -> None:
        await self._queue.put(self._END)

    async def aclose(self) -> None:
        self.closed += 1


class _FakeHarness:
    def __init__(self, *, capabilities: frozenset[HarnessCapability] = frozenset(), fail_start: bool = False) -> None:
        self._card = HarnessCard(name="fake", implementation_version="1", capabilities=capabilities)
        self.state = HarnessState.TERMINATED
        self.cursor = _Cursor()
        self.contexts: list[HarnessContext] = []
        self.sends: list[tuple[HarnessInput, DeliveryMode]] = []
        self.aborts: list[AbortMode] = []
        self.stops = 0
        self.sequence = 0
        self.fail_start = fail_start

    @property
    def card(self) -> HarnessCard:
        return self._card

    @property
    def provider_session_id(self) -> str:
        return "fake-session"

    @property
    def event_buffer_config(self) -> EventBufferConfig:
        return EventBufferConfig(capacity=8)

    async def start(self, context: HarnessContext) -> None:
        if self.fail_start:
            raise RuntimeError("no sdk")
        self.contexts.append(context)
        self.state = HarnessState.IDLE

    async def stop(self) -> None:
        self.stops += 1
        self.state = HarnessState.TERMINATED
        await self.cursor.finish()

    def events(self) -> _Cursor:
        return self.cursor

    def turn_events(self, turn_id: str | None = None) -> _Cursor:
        _ = turn_id
        return self.cursor

    async def send(self, content: HarnessInput, *, mode: DeliveryMode = DeliveryMode.AUTO) -> SendReceipt:
        self.sends.append((content, mode))
        return SendReceipt(message_id=f"m{len(self.sends)}", turn_id="turn-1", accepted_mode=mode)

    async def abort(self, *, mode: AbortMode = AbortMode.GRACEFUL) -> None:
        self.aborts.append(mode)

    async def pause(self) -> None:
        raise UnsupportedHarnessCapabilityError("no pause")

    async def resume(self, *, query: HarnessInput | None = None) -> None:
        _ = query

    async def export_checkpoint(self) -> None:
        return None

    async def emit(self, payload: Any, *, item_id: str | None = None) -> None:
        self.sequence += 1
        await self.cursor.put(
            HarnessEvent(
                sequence=self.sequence,
                timestamp=float(self.sequence),
                event=payload,
                host_session_id="host",
                agent_id="agent",
                turn_id="turn-1",
                item_id=item_id,
            )
        )


def _context() -> HarnessContext:
    return HarnessContext(agent_name="worker", agent_id="agent", host_session_id="host", system_prompt="")


class _FakeToolGateway:
    def __init__(self) -> None:
        self.invocations: list[ToolInvocation] = []

    async def definitions(self) -> tuple[ToolDefinition, ...]:
        return ()

    async def invoke(self, invocation: ToolInvocation) -> ToolExecutionResult:
        self.invocations.append(invocation)
        return ToolExecutionResult(content={"ok": True})


async def _drain(adapter: HarnessIOAdapter) -> list[Any]:
    return [chunk async for chunk in adapter.outputs()]


@pytest.mark.asyncio
async def test_dynamic_tool_call_routes_to_context_tool_gateway() -> None:
    harness = _FakeHarness()
    gateway = _FakeToolGateway()
    adapter = HarnessIOAdapter(harness)
    await adapter.start(
        HarnessContext(
            agent_name="worker",
            agent_id="agent",
            host_session_id="host",
            system_prompt="",
            tools=gateway,
        )
    )

    response = await adapter.handle(
        DynamicToolCallRequest(
            request_id="request-1",
            call_id="call-1",
            tool_name="view_task",
            arguments={"task_id": "task-1"},
        )
    )

    assert isinstance(response, DynamicToolCallResponse)
    assert response.status is InteractionResponseStatus.COMPLETED
    assert response.result == {"ok": True}
    assert response.is_error is False
    assert gateway.invocations == [ToolInvocation(call_id="call-1", name="view_task", arguments={"task_id": "task-1"})]
    await adapter.stop()


@pytest.mark.asyncio
async def test_outputs_and_tool_items_project_to_deepagent_chunks() -> None:
    harness = _FakeHarness()
    adapter = HarnessIOAdapter(harness)
    await adapter.start(_context())
    await harness.emit(OutputEvent(output_id="a", kind=OutputKind.TEXT, content="Hel", operation=OutputOperation.DELTA))
    await harness.emit(
        OutputEvent(output_id="a", kind=OutputKind.TEXT, content="Hello", operation=OutputOperation.FINAL)
    )
    await harness.emit(
        OutputEvent(
            output_id="r",
            kind=OutputKind.TEXT,
            content="think",
            operation=OutputOperation.FINAL,
            channel=OutputChannel.REASONING,
        )
    )
    await harness.emit(
        ItemLifecycleEvent(
            kind=ItemEventKind.STARTED, item_type="tool", data={"name": "shell", "arguments": {"cmd": "ls"}}
        ),
        item_id="call-1",
    )
    await harness.emit(
        ItemLifecycleEvent(kind=ItemEventKind.COMPLETED, item_type="tool", data={"tool_name": "shell", "result": "ok"}),
        item_id="call-1",
    )
    await adapter.stop()
    chunks = await _drain(adapter)
    assert [(chunk.type, chunk.index) for chunk in chunks] == [
        ("llm_output", 0),
        ("llm_output", 1),
        ("llm_reasoning", 2),
        ("tool_call", 3),
        ("tool_result", 4),
    ]
    assert [chunk.payload["content"] for chunk in chunks[:2]] == ["Hel", "lo"]
    assert chunks[3].payload == {"name": "shell", "arguments": '{"cmd":"ls"}', "tool_call_id": "call-1"}
    assert chunks[4].payload["result"] == "ok"
    assert harness.cursor.closed == 1
    started = harness.contexts[0]
    assert HostCapability.USER_INPUT in started.host_capabilities
    assert started.interactions is adapter


@pytest.mark.asyncio
async def test_turn_lifecycle_projection_is_disabled_by_default() -> None:
    harness = _FakeHarness()
    adapter = HarnessIOAdapter(harness)
    await adapter.start(_context())
    await harness.emit(TurnLifecycleEvent(kind=TurnEventKind.STARTED))
    await harness.emit(
        TurnLifecycleEvent(
            kind=TurnEventKind.FINISHED,
            result=TurnResult(status=TurnStatus.COMPLETED, final_output="done"),
        )
    )

    await adapter.stop()

    assert await _drain(adapter) == []


def _text(output_id: str, content: str, operation: OutputOperation = OutputOperation.DELTA) -> OutputEvent:
    return OutputEvent(output_id=output_id, kind=OutputKind.TEXT, content=content, operation=operation)


def _finished(final_output: str | None) -> TurnLifecycleEvent:
    return TurnLifecycleEvent(
        kind=TurnEventKind.FINISHED,
        result=TurnResult(status=TurnStatus.COMPLETED, final_output=final_output),
    )


@pytest.mark.asyncio
async def test_turn_answer_is_the_reply_segment_after_the_last_tool_call() -> None:
    """A turn whose reply spans messages (a steer answered in its own cycle) answers with all of it."""
    harness = _FakeHarness()
    adapter = HarnessIOAdapter(harness, emit_turn_answer=True)
    await adapter.start(_context())
    await harness.emit(TurnLifecycleEvent(kind=TurnEventKind.STARTED))
    await harness.emit(_text("m1", "Reading."))
    await harness.emit(
        ItemLifecycleEvent(kind=ItemEventKind.STARTED, item_type="tool", data={"name": "shell", "arguments": {}}),
        item_id="call-1",
    )
    await harness.emit(
        ItemLifecycleEvent(kind=ItemEventKind.COMPLETED, item_type="tool", data={"tool_name": "shell", "result": "ok"}),
        item_id="call-1",
    )
    await harness.emit(_text("m2", "First reply. "))
    await harness.emit(_text("m2", "First reply. ", OutputOperation.FINAL))
    await harness.emit(_text("m3", "Second reply."))
    await harness.emit(_finished("Second reply."))
    await adapter.stop()

    chunks = await _drain(adapter)
    assert chunks[-1].type == "answer"
    assert chunks[-1].payload == {"output": "First reply. Second reply.", "result_type": "answer"}


@pytest.mark.asyncio
async def test_turn_answer_falls_back_to_the_final_output_when_nothing_streamed() -> None:
    harness = _FakeHarness()
    adapter = HarnessIOAdapter(harness, emit_turn_answer=True)
    await adapter.start(_context())
    await harness.emit(TurnLifecycleEvent(kind=TurnEventKind.STARTED))
    await harness.emit(_finished("Done."))
    await harness.emit(TurnLifecycleEvent(kind=TurnEventKind.STARTED))
    await harness.emit(_finished(None))
    await adapter.stop()

    chunks = await _drain(adapter)
    assert [(chunk.type, chunk.payload) for chunk in chunks] == [
        ("answer", {"output": "Done.", "result_type": "answer"})
    ]


@pytest.mark.asyncio
async def test_turn_answer_does_not_repeat_text_streamed_before_a_trailing_tool_call() -> None:
    """Text before a tool call, then nothing: the turn closes without restating that text.

    Claude reports the last text it saw as ``final_output`` when the turn ended
    on a tool call; the host already showed that text before the call.
    """
    harness = _FakeHarness()
    adapter = HarnessIOAdapter(harness, emit_turn_answer=True)
    await adapter.start(_context())
    await harness.emit(TurnLifecycleEvent(kind=TurnEventKind.STARTED))
    await harness.emit(_text("m1", "Let me check the repo."))
    await harness.emit(
        ItemLifecycleEvent(kind=ItemEventKind.STARTED, item_type="tool", data={"name": "shell", "arguments": {}}),
        item_id="call-1",
    )
    await harness.emit(
        ItemLifecycleEvent(kind=ItemEventKind.COMPLETED, item_type="tool", data={"tool_name": "shell", "result": "ok"}),
        item_id="call-1",
    )
    await harness.emit(_finished("Let me check the repo."))
    # The next turn starts afresh: with nothing streamed, final_output answers.
    await harness.emit(TurnLifecycleEvent(kind=TurnEventKind.STARTED))
    await harness.emit(_finished("Done."))
    await adapter.stop()

    answers = [chunk.payload for chunk in await _drain(adapter) if chunk.type == "answer"]
    assert answers == [{"output": "Done.", "result_type": "answer"}]


@pytest.mark.asyncio
async def test_output_ids_reused_by_the_next_turn_still_reach_the_stream() -> None:
    """Output ids are per turn: a FINAL-only reply of the next turn must not read as a stale snapshot."""
    harness = _FakeHarness()
    adapter = HarnessIOAdapter(harness)
    await adapter.start(_context())
    await harness.emit(TurnLifecycleEvent(kind=TurnEventKind.STARTED))
    await harness.emit(_text("claude-output:1:0:answer", "hello"))
    await harness.emit(TurnLifecycleEvent(kind=TurnEventKind.STARTED))
    await harness.emit(_text("claude-output:1:0:answer", "world", OutputOperation.FINAL))
    await adapter.stop()

    chunks = await _drain(adapter)
    assert [chunk.payload["content"] for chunk in chunks] == ["hello", "world"]


@pytest.mark.asyncio
async def test_turn_lifecycle_projection_preserves_output_order_and_ignores_pause_resume() -> None:
    harness = _FakeHarness()
    adapter = HarnessIOAdapter(harness, emit_turn_lifecycle=True)
    await adapter.start(_context())
    await harness.emit(TurnLifecycleEvent(kind=TurnEventKind.STARTED))
    await harness.emit(
        OutputEvent(
            output_id="answer",
            kind=OutputKind.TEXT,
            content="hello",
            operation=OutputOperation.DELTA,
        )
    )
    await harness.emit(TurnLifecycleEvent(kind=TurnEventKind.PAUSED))
    await harness.emit(TurnLifecycleEvent(kind=TurnEventKind.RESUMED))
    await harness.emit(
        TurnLifecycleEvent(
            kind=TurnEventKind.FINISHED,
            result=TurnResult(status=TurnStatus.COMPLETED, final_output="complete"),
        )
    )

    await adapter.stop()
    chunks = await _drain(adapter)

    assert [(chunk.type, chunk.index) for chunk in chunks] == [
        (TURN_LIFECYCLE, 0),
        ("llm_output", 1),
        (TURN_LIFECYCLE, 2),
    ]
    assert chunks[0].payload == {"turn_id": "turn-1", "kind": "started"}
    assert chunks[2].payload == {
        "turn_id": "turn-1",
        "kind": "finished",
        "final_output": "complete",
    }


@pytest.mark.asyncio
async def test_failed_turn_lifecycle_marker_keeps_error_details() -> None:
    harness = _FakeHarness()
    adapter = HarnessIOAdapter(harness, emit_turn_lifecycle=True)
    await adapter.start(_context())
    await harness.emit(
        TurnLifecycleEvent(
            kind=TurnEventKind.FAILED,
            result=TurnResult(
                status=TurnStatus.FAILED,
                error=TurnError(message="provider failed", code="provider_error"),
            ),
        )
    )

    await adapter.stop()
    chunks = await _drain(adapter)

    assert chunks[0].payload == {
        "turn_id": "turn-1",
        "kind": "failed",
        "error_message": "provider failed",
        "error_code": "provider_error",
    }


@pytest.mark.asyncio
async def test_aborted_turn_lifecycle_marker_keeps_termination_kind() -> None:
    harness = _FakeHarness()
    adapter = HarnessIOAdapter(harness, emit_turn_lifecycle=True)
    await adapter.start(_context())
    await harness.emit(
        TurnLifecycleEvent(
            kind=TurnEventKind.ABORTED,
            result=TurnResult(
                status=TurnStatus.INTERRUPTED,
                termination=TurnTermination(kind=TurnTerminationKind.USER_ABORT),
            ),
        )
    )

    await adapter.stop()
    chunks = await _drain(adapter)

    assert chunks[0].payload == {
        "turn_id": "turn-1",
        "kind": "aborted",
        "termination_kind": "user_abort",
    }


@pytest.mark.asyncio
async def test_completed_tool_item_keeps_rendered_result_as_a_separate_field() -> None:
    harness = _FakeHarness()
    adapter = HarnessIOAdapter(harness)
    await adapter.start(_context())
    await harness.emit(
        ItemLifecycleEvent(
            kind=ItemEventKind.COMPLETED,
            item_type="tool",
            data={"tool_name": "glob", "result": {"success": True, "data": {"n": 1}}, "rendered_result": "/a.py"},
        ),
        item_id="call-1",
    )
    await adapter.stop()
    chunks = await _drain(adapter)

    assert chunks[-1].payload == {
        "tool_name": "glob",
        "result": {"success": True, "data": {"n": 1}},
        "tool_call_id": "call-1",
        "rendered_result": "/a.py",
    }


@pytest.mark.asyncio
async def test_user_input_request_round_trips_through_interactive_input() -> None:
    harness = _FakeHarness()
    adapter = HarnessIOAdapter(harness)
    await adapter.start(_context())
    request = UserInputRequest(request_id="ask-1", prompt="favorite color?", choices=("red", "teal"))
    pending = asyncio.create_task(adapter.handle(request))
    await asyncio.sleep(0.01)
    assert adapter.has_pending_interrupt()
    assert adapter.pending_interrupt_ids == ("ask-1",)
    interactive = InteractiveInput()
    interactive.update("ask-1", {"answers": {"favorite color?": "teal"}})
    assert adapter.is_pending_interrupt_resume_valid(interactive)
    assert await adapter.send(interactive) is None
    response = await pending
    assert response.status is InteractionResponseStatus.COMPLETED
    assert response.content["answers"]["favorite color?"] == "teal"
    assert harness.sends == []
    await adapter.stop()
    chunks = await _drain(adapter)
    assert chunks[0].type == INTERACTION
    assert chunks[0].payload.id == "ask-1"
    assert chunks[0].payload.value["choices"] == ["red", "teal"]
    logger.info("interaction chunk: %s", chunks[0].payload)


@pytest.mark.asyncio
async def test_pending_interaction_can_be_answered_by_its_interrupt_id() -> None:
    harness = _FakeHarness()
    adapter = HarnessIOAdapter(harness)
    await adapter.start(_context())
    request = UserInputRequest(request_id="ask-2", prompt="favorite color?")
    pending = asyncio.create_task(adapter.handle(request))
    await asyncio.sleep(0.01)
    interactive = InteractiveInput()
    interactive.answer("ask-2", {"answers": {"favorite color?": "red"}})
    assert adapter.is_pending_interrupt_resume_valid(interactive)
    assert await adapter.send(interactive) is None
    response = await pending
    assert response.content["answers"]["favorite color?"] == "red"
    assert harness.sends == []
    await adapter.stop()
    chunks = await _drain(adapter)
    assert chunks[0].payload.value["interrupt_id"] == "ask-2"


@pytest.mark.asyncio
async def test_unmatched_interactive_input_is_forwarded_to_the_provider() -> None:
    harness = _FakeHarness()
    adapter = HarnessIOAdapter(harness)
    await adapter.start(_context())
    interactive = InteractiveInput()
    interactive.update("unknown", "value")
    receipt = await adapter.send(interactive)
    assert receipt is not None
    sent, mode = harness.sends[0]
    assert mode is DeliveryMode.AUTO
    assert sent.metadata["kind"] == INTERACTIVE_INPUT_KIND
    assert sent.content["user_inputs"]["unknown"] == "value"
    await adapter.stop()


@pytest.mark.asyncio
async def test_tool_approval_is_auto_allowed_by_default_and_asked_when_disabled() -> None:
    harness = _FakeHarness()
    adapter = HarnessIOAdapter(harness)
    await adapter.start(_context())
    request = ToolApprovalRequest(request_id="approve-1", call_id="c1", tool_name="shell")
    response = await adapter.handle(request)
    assert response.decision is ToolApprovalDecision.ALLOW
    await adapter.stop()

    strict = HarnessIOAdapter(_FakeHarness(), auto_approve_tools=False)
    await strict.start(_context())
    pending = asyncio.create_task(strict.handle(request))
    await asyncio.sleep(0.01)
    interactive = InteractiveInput()
    interactive.update("approve-1", {"approved": False, "feedback": "not now"})
    await strict.send(interactive)
    denied = await pending
    assert denied.decision is ToolApprovalDecision.DENY
    assert denied.reason == "not now"
    await strict.stop()


@pytest.mark.asyncio
async def test_an_agent_approval_is_asked_even_when_tools_are_auto_approved() -> None:
    adapter = HarnessIOAdapter(_FakeHarness())
    await adapter.start(_context())
    request = ToolApprovalRequest(
        request_id="intr_1",
        call_id="c1",
        tool_name="delete_all",
        provider_data={"kind": "permission", "interrupt_id": "intr_1"},
    )
    pending = asyncio.create_task(adapter.handle(request))
    await asyncio.sleep(0.01)
    assert not pending.done()
    interactive = InteractiveInput()
    interactive.answer("intr_1", interrupt_answer("permission", approved=True, remember=True))
    await adapter.send(interactive)
    assert (await pending).decision is ToolApprovalDecision.ALLOW_FOR_SESSION
    await adapter.stop()


def test_approval_answers_keep_their_decision() -> None:
    request = ToolApprovalRequest(request_id="intr_1", call_id="c1", tool_name="simplify_skill_experiences")

    def decision(value: Any) -> ToolApprovalDecision:
        return _response_for(request, value).decision

    assert decision(interrupt_answer("skill_evolution_approval", approved=False, feedback="no")) is (
        ToolApprovalDecision.DENY
    )
    assert decision({"action": "allow_always"}) is ToolApprovalDecision.ALLOW_FOR_SESSION
    assert decision({"action": "allow_once"}) is ToolApprovalDecision.ALLOW
    assert decision({"feedback": "unclear"}) is ToolApprovalDecision.DENY
    assert decision(True) is ToolApprovalDecision.ALLOW


def test_approval_answers_read_typed_words_and_edits() -> None:
    request = ToolApprovalRequest(request_id="intr_1", call_id="c1", tool_name="doc_tool")

    def respond(value: Any) -> ToolApprovalResponse:
        return _response_for(request, value)

    assert respond("yes").decision is ToolApprovalDecision.ALLOW
    assert respond("always").decision is ToolApprovalDecision.ALLOW_FOR_SESSION
    assert respond("no").decision is ToolApprovalDecision.DENY
    assert respond("not now").reason == "not now"
    edited = respond({"updated_arguments": {"x": "SAFE"}})
    assert edited.decision is ToolApprovalDecision.ALLOW and edited.updated_arguments == {"x": "SAFE"}
    for value in ({}, 1, None):
        assert respond(value).decision is ToolApprovalDecision.DENY
    # A host may send the human's decision as a form string, not a bool.
    assert respond({"approved": "false"}).decision is ToolApprovalDecision.DENY
    assert respond({"approved": "no"}).decision is ToolApprovalDecision.DENY
    assert respond({"approved": "true"}).decision is ToolApprovalDecision.ALLOW
    assert respond({"approved": "yes"}).decision is ToolApprovalDecision.ALLOW
    assert respond({"approved": True}).decision is ToolApprovalDecision.ALLOW
    assert respond({"approved": False}).decision is ToolApprovalDecision.DENY
    # Non-bool, non-string values fail closed (bool(1) would have approved).
    assert respond({"approved": 1}).decision is ToolApprovalDecision.DENY
    remembered = respond({"approved": True, "auto_confirm": "true"})
    assert remembered.decision is ToolApprovalDecision.ALLOW_FOR_SESSION
    # Omitted persist_allow keeps the legacy permanent-allow default.
    assert remembered.provider_data.get("persist_allow") is True
    not_remembered = respond({"approved": True, "auto_confirm": "false"})
    assert not_remembered.decision is ToolApprovalDecision.ALLOW
    assert "persist_allow" not in not_remembered.provider_data
    # Form-string persist_allow=false must stay session-only, not permanent.
    session_only = respond({"approved": True, "auto_confirm": "true", "persist_allow": "false"})
    assert session_only.decision is ToolApprovalDecision.ALLOW_FOR_SESSION
    assert "persist_allow" not in session_only.provider_data
    session_only_no = respond({"approved": True, "auto_confirm": True, "persist_allow": "no"})
    assert session_only_no.decision is ToolApprovalDecision.ALLOW_FOR_SESSION
    assert "persist_allow" not in session_only_no.provider_data
    session_only_bool = respond({"approved": True, "auto_confirm": True, "persist_allow": False})
    assert session_only_bool.decision is ToolApprovalDecision.ALLOW_FOR_SESSION
    assert "persist_allow" not in session_only_bool.provider_data
    permanent = respond({"approved": True, "auto_confirm": True, "persist_allow": "true"})
    assert permanent.decision is ToolApprovalDecision.ALLOW_FOR_SESSION
    assert permanent.provider_data.get("persist_allow") is True


@pytest.mark.asyncio
async def test_delivery_mode_follows_state_and_capabilities() -> None:
    steerable = _FakeHarness(capabilities=frozenset({HarnessCapability.STEER}))
    adapter = HarnessIOAdapter(steerable)
    await adapter.start(_context())
    assert adapter.delivery_mode(immediate=True) is DeliveryMode.AUTO
    steerable.state = HarnessState.RUNNING
    assert adapter.delivery_mode(immediate=True) is DeliveryMode.STEER
    assert adapter.delivery_mode(immediate=False) is DeliveryMode.FOLLOW_UP
    await adapter.send("text", immediate=True)
    assert steerable.sends[-1][1] is DeliveryMode.STEER
    await adapter.stop()

    plain = _FakeHarness()
    adapter = HarnessIOAdapter(plain)
    await adapter.start(_context())
    plain.state = HarnessState.RUNNING
    assert adapter.delivery_mode(immediate=True) is DeliveryMode.FOLLOW_UP
    await adapter.stop()


@pytest.mark.asyncio
async def test_abort_uses_the_declared_capability_or_stops() -> None:
    graceful_only = _FakeHarness(capabilities=frozenset({HarnessCapability.GRACEFUL_ABORT}))
    adapter = HarnessIOAdapter(graceful_only)
    await adapter.start(_context())
    await adapter.abort(immediate=True)
    assert graceful_only.aborts == [AbortMode.GRACEFUL]
    await adapter.stop()

    none = _FakeHarness()
    adapter = HarnessIOAdapter(none, stop_on_unsupported_force_abort=True)
    await adapter.start(_context())
    none.state = HarnessState.RUNNING
    await adapter.abort(immediate=True)
    assert none.stops == 1

    running = _FakeHarness()
    adapter = HarnessIOAdapter(running)
    await adapter.start(_context())
    running.state = HarnessState.RUNNING
    with pytest.raises(UnsupportedHarnessCapabilityError):
        await adapter.abort(immediate=False)
    with pytest.raises(UnsupportedHarnessCapabilityError):
        await adapter.pause()
    await adapter.stop()


@pytest.mark.asyncio
async def test_failed_start_stops_the_harness_and_propagates() -> None:
    harness = _FakeHarness(fail_start=True)
    adapter = HarnessIOAdapter(harness)
    with pytest.raises(RuntimeError, match="no sdk"):
        await adapter.start(_context())
    assert harness.stops == 1
    await adapter.stop()


@pytest.mark.asyncio
async def test_provider_interaction_requests_are_declined_without_a_handler() -> None:
    harness = _FakeHarness()
    adapter = HarnessIOAdapter(harness)
    await adapter.start(_context())
    assert HostCapability.PROVIDER_INTERACTION not in harness.contexts[0].host_capabilities
    request = ProviderInteractionRequest(
        request_id="ext-1", provider="fake", request_type="auth_fallback", schema_version="1", payload={}
    )
    response = await adapter.handle(request)
    assert isinstance(response, ProviderInteractionResponse)
    assert response.status is InteractionResponseStatus.DECLINED
    await adapter.stop()


@pytest.mark.asyncio
async def test_provider_interaction_requests_route_to_the_bound_handler() -> None:
    harness = _FakeHarness()
    seen: list[ProviderInteractionRequest] = []

    async def _handler(request: ProviderInteractionRequest) -> ProviderInteractionResponse:
        seen.append(request)
        return ProviderInteractionResponse(request_id=request.request_id, status=InteractionResponseStatus.COMPLETED)

    adapter = HarnessIOAdapter(harness, provider_interaction_handler=_handler)
    await adapter.start(_context())
    assert HostCapability.PROVIDER_INTERACTION in harness.contexts[0].host_capabilities
    request = ProviderInteractionRequest(
        request_id="ext-2", provider="fake", request_type="auth_fallback", schema_version="1", payload={"model": "m"}
    )
    response = await adapter.handle(request)
    logger.info("provider interaction response: %s", response)
    assert response.status is InteractionResponseStatus.COMPLETED
    assert seen[0].payload == {"model": "m"}
    await adapter.stop()
