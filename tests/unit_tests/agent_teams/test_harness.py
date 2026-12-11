# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for ``openjiuwen.agent_teams.harness.TeamHarness``.

TeamHarness is the sole adapter between TeamAgent and a NativeHarness-backed
DeepAgent brain. These tests cover its three contracts:

1. ``build`` constructs a NativeHarness over a provider that mounts the team
   rails in a load-bearing order, then eagerly initializes the team-tool rail
   on the configured native so the LLM-visible ability snapshot is populated.
2. The interaction surface (``send`` / ``abort`` / ``outputs`` /
   ``subscribe`` / ``register_rail`` / ``find_rails``)
   forwards to the native.
3. State queries (``has_pending_interrupt`` /
   ``is_pending_interrupt_resume_valid``) tolerate a missing session and missing
   interruption state without raising, and read the agent session that survives
   a native ``loop_session`` cleanup.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import asyncio

from openjiuwen.agent_teams.harness import TeamHarness
from openjiuwen.agent_teams.harness import team_harness as harness_module
from openjiuwen.agent_teams.harness.native_harness import HarnessState, NativeHarness, _CmdStop
from openjiuwen.agent_teams.schema.team import TeamRole
from openjiuwen.core.context_engine.context.cancellation import (
    CancellationCause,
    clear_cancellation_cause,
    mark_cancellation_cause,
)
from openjiuwen.core.foundation.llm import AssistantMessage
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.session.interaction.interactive_input import InteractiveInput
from openjiuwen.core.single_agent.interrupt.response import InterruptRequest
from openjiuwen.core.single_agent.interrupt.state import (
    INTERRUPTION_KEY,
    ToolInterruptEntry,
    ToolInterruptionState,
)


class _FakeNative:
    """Minimal stand-in for NativeHarness used by ``build`` tests.

    Forward construction passes the team-side rails as ``extra_rails`` rather
    than mounting them through a provider closure. The constructor configures
    itself synchronously (resolving the spec's parts and adopting
    ``parts.config`` as ``deep_config``) — enough for ``build`` to read
    ``deep_config.sys_operation`` / ``workspace`` when eager-initializing the
    team-tool rail. The real native's async init / supervisor are out of scope.
    """

    def __init__(
        self,
        agent_spec: Any,
        build_context: Any = None,
        extra_rails: Any = None,
    ) -> None:
        self.agent_spec = agent_spec
        self.build_context = build_context
        self.extra_rails = list(extra_rails) if extra_rails else []
        self.deep_config: Any = None
        self._prepare_config()

    def _prepare_config(self) -> None:
        self.deep_config = self.agent_spec.resolve_parts(self.build_context).config


def _stub_native(
    *,
    workspace: Any = None,
    sys_operation: Any = None,
    model: Any = None,
    loop_session: Any = None,
) -> MagicMock:
    """Return a MagicMock shaped like the NativeHarness the harness forwards to."""
    native = MagicMock(name="NativeHarness")
    native.add_rail = MagicMock()
    native.register_rail = AsyncMock()
    native.unregister_rail = AsyncMock()
    native.send = AsyncMock()
    native.abort = AsyncMock()
    native.pause = AsyncMock()
    native.subscribe = AsyncMock()
    native.deep_config = SimpleNamespace(
        workspace=workspace,
        sys_operation=sys_operation,
        model=model,
    )
    native.loop_session = loop_session
    return native


def _spec_with_parts(*, workspace: Any = None, sys_operation: Any = None) -> MagicMock:
    """Return a DeepAgentSpec mock whose ``resolve_parts`` yields a config the
    eager team-tool init can read (forward construction)."""
    spec = MagicMock(name="DeepAgentSpec")
    spec.resolve_parts.return_value = SimpleNamespace(
        config=SimpleNamespace(
            workspace=workspace,
            sys_operation=sys_operation,
            completion_timeout=600.0,
        ),
    )
    return spec


def _make_harness(native: MagicMock) -> TeamHarness:
    """Wire a TeamHarness whose runtime/native target is ``native``."""
    return TeamHarness(
        MagicMock(name="DeepAgentSpec"),
        None,
        native,
        role=TeamRole.LEADER,
        member_name="leader",
    )


# ---------------------------------------------------------------------------
# build()
# ---------------------------------------------------------------------------


def test_build_constructs_native_from_spec(monkeypatch: pytest.MonkeyPatch) -> None:
    """build forwards the spec + context to NativeHarness (forward construction)
    and prepares its config. The team rails ride in ``agent_spec.rails`` and
    mount through the spec build + ensure_initialized path, not via build
    params, so build no longer hand-mounts or eager-inits them."""
    monkeypatch.setattr(harness_module, "NativeHarness", _FakeNative)
    spec = _spec_with_parts(workspace="WS", sys_operation="SYS")

    harness = TeamHarness.build(
        agent_spec=spec,
        role=TeamRole.LEADER,
        member_name="leader",
    )

    native = harness.inner_agent
    assert isinstance(native, _FakeNative)
    assert native.agent_spec is spec
    spec.resolve_parts.assert_called_once()
    # Constructor config ran (deep_config adopted from the spec's parts).
    assert native.deep_config is not None


# ---------------------------------------------------------------------------
# Interaction surface (forwarded to the native)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_send_forwards_to_native() -> None:
    native = _stub_native()
    harness = _make_harness(native)

    await harness.send("hello", immediate=True)

    native.send.assert_awaited_once_with("hello", immediate=True)


@pytest.mark.asyncio
async def test_abort_forwards_to_native() -> None:
    """``abort`` is the cancel seam — must reach the native with its mode.

    Only forwards while a run cycle is live; ``start`` binds an active agent
    session, so the test simulates that to exercise the forwarding path.
    """
    native = _stub_native()
    harness = _make_harness(native)
    harness._active_agent_session = MagicMock(name="agent_session")

    await harness.abort(immediate=True)

    native.abort.assert_awaited_once_with(immediate=True)


@pytest.mark.asyncio
async def test_abort_is_noop_without_active_cycle() -> None:
    """abort must not reach a never-started / already-stopped native."""
    native = _stub_native()
    harness = _make_harness(native)
    # No active agent session bound (native never started / already stopped).

    await harness.abort(immediate=True)

    native.abort.assert_not_awaited()


@pytest.mark.asyncio
async def test_pause_forwards_to_native() -> None:
    native = _stub_native()
    harness = _make_harness(native)
    harness._active_agent_session = MagicMock(name="agent_session")

    await harness.pause()

    native.pause.assert_awaited_once_with()


def test_outputs_delegates_to_native() -> None:
    native = _stub_native()
    sentinel = object()
    native.outputs = MagicMock(return_value=sentinel)
    harness = _make_harness(native)

    assert harness.outputs() is sentinel
    native.outputs.assert_called_once_with()


def test_dynamic_tools_survive_native_rebuild() -> None:
    first_native = _stub_native()
    second_native = _stub_native()
    harness = _make_harness(first_native)
    tool = SimpleNamespace(card=SimpleNamespace(name="org_dissolve_organization"))

    harness.add_tool(tool)
    harness._native = second_native
    harness._remount_dynamic_tools()

    first_native.ability_manager.add_ability.assert_called_once_with(tool.card, tool)
    second_native.ability_manager.add_ability.assert_called_once_with(tool.card, tool)


def test_remove_dynamic_tool_prevents_rebuild_remount() -> None:
    first_native = _stub_native()
    second_native = _stub_native()
    harness = _make_harness(first_native)
    tool = SimpleNamespace(card=SimpleNamespace(name="org_dissolve_organization"))

    harness.add_tool(tool)
    harness.remove_tool("org_dissolve_organization")
    harness._native = second_native
    harness._remount_dynamic_tools()

    second_native.ability_manager.add_ability.assert_not_called()


@pytest.mark.asyncio
async def test_subscribe_forwards_to_native() -> None:
    native = _stub_native()
    harness = _make_harness(native)
    state_cb = MagicMock(name="state_cb")
    round_cb = MagicMock(name="round_cb")

    await harness.subscribe(on_state=state_cb, on_round=round_cb)

    native.subscribe.assert_awaited_once_with(on_state=state_cb, on_round=round_cb)


@pytest.mark.asyncio
async def test_register_and_unregister_rail_forward() -> None:
    native = _stub_native()
    harness = _make_harness(native)
    rail = MagicMock(name="DynamicRail")

    await harness.register_rail(rail)
    await harness.unregister_rail(rail)

    native.register_rail.assert_awaited_once_with(rail)
    native.unregister_rail.assert_awaited_once_with(rail)


def test_find_rails_delegates_to_native() -> None:
    """find_rails forwards the type query to the underlying native."""
    from openjiuwen.harness.rails import TeamSkillRail

    native = _stub_native()
    skill_rail = MagicMock(name="TeamSkillRail")
    native.find_rails_by_type = MagicMock(return_value=[skill_rail])
    harness = _make_harness(native)

    found = harness.find_rails(TeamSkillRail)

    native.find_rails_by_type.assert_called_once_with((TeamSkillRail,))
    assert found == [skill_rail]


def test_find_rails_returns_empty_when_no_match() -> None:
    """find_rails returns an empty list when no rail of the type is mounted."""
    from openjiuwen.harness.rails import TeamSkillRail

    native = _stub_native()
    native.find_rails_by_type = MagicMock(return_value=[])
    harness = _make_harness(native)

    assert harness.find_rails(TeamSkillRail) == []


# ---------------------------------------------------------------------------
# State queries
# ---------------------------------------------------------------------------


def test_has_pending_interrupt_returns_false_without_session() -> None:
    native = _stub_native(loop_session=None)
    harness = _make_harness(native)

    assert harness.has_pending_interrupt() is False


def test_has_pending_interrupt_returns_false_without_state() -> None:
    session = MagicMock(name="LoopSession")
    session.get_state.return_value = None
    native = _stub_native(loop_session=session)
    harness = _make_harness(native)

    assert harness.has_pending_interrupt() is False


def test_has_pending_interrupt_returns_true_when_state_present() -> None:
    session = MagicMock(name="LoopSession")
    session.get_state.return_value = SimpleNamespace(interrupted_tools={})
    native = _stub_native(loop_session=session)
    harness = _make_harness(native)

    assert harness.has_pending_interrupt() is True


def _paused_state(**interrupt_ids: str) -> ToolInterruptionState:
    """A paused state with one interrupt per tool call: ``call_id=interrupt_id``."""
    calls = [ToolCall(id=call_id, type="function", name="tool", arguments="{}") for call_id in interrupt_ids]
    return ToolInterruptionState(
        ai_message=AssistantMessage(content="", tool_calls=calls),
        iteration=0,
        interrupted_tools={
            call.id: ToolInterruptEntry(
                tool_call=call, interrupt_requests={call.id: InterruptRequest(interrupt_id=interrupt_ids[call.id])}
            )
            for call in calls
        },
    )


def test_pending_interrupt_read_from_active_agent_session_after_loop_cleanup() -> None:
    """ask_user interrupts can outlive native ``loop_session`` cleanup.

    When ``loop_session`` is None, the harness falls back to the active agent
    session bound at ``start`` — so a pending interrupt is still visible and a
    matching resume is still valid.
    """
    pending_state = _paused_state(**{"tool-ask-1": "intr_ask"})

    class _AgentSession:
        def get_state(self, key: str) -> Any:
            return pending_state if key == INTERRUPTION_KEY else None

    native = _stub_native(loop_session=None)
    harness = _make_harness(native)
    # Mimic the session bound during start(team_session=...).
    harness._active_agent_session = _AgentSession()

    interactive = InteractiveInput()
    interactive.update("tool-ask-1", {"answers": {"framework": "React"}})

    assert harness.has_pending_interrupt() is True
    assert harness.is_pending_interrupt_resume_valid(interactive) is True


def test_is_pending_interrupt_resume_valid_rejects_non_interactive_input() -> None:
    native = _stub_native()
    harness = _make_harness(native)

    assert harness.is_pending_interrupt_resume_valid("not an interactive input") is False


def test_is_pending_interrupt_resume_valid_returns_false_without_pending_ids() -> None:
    """No interrupted tools means no resume is valid."""
    session = MagicMock(name="LoopSession")
    session.get_state.return_value = _paused_state()
    native = _stub_native(loop_session=session)
    harness = _make_harness(native)

    interactive = InteractiveInput()
    interactive.update("call-1", {"approved": True})

    assert harness.is_pending_interrupt_resume_valid(interactive) is False


def test_is_pending_interrupt_resume_valid_accepts_matching_ids() -> None:
    session = MagicMock(name="LoopSession")
    session.get_state.return_value = _paused_state(**{"call-1": "intr_1"})
    native = _stub_native(loop_session=session)
    harness = _make_harness(native)

    interactive = InteractiveInput()
    interactive.update("call-1", {"approved": True})

    assert harness.is_pending_interrupt_resume_valid(interactive) is True


def test_is_pending_interrupt_resume_valid_rejects_mismatched_ids() -> None:
    session = MagicMock(name="LoopSession")
    session.get_state.return_value = _paused_state(**{"call-1": "intr_1"})
    native = _stub_native(loop_session=session)
    harness = _make_harness(native)

    interactive = InteractiveInput()
    interactive.update("call-2", {"approved": True})

    assert harness.is_pending_interrupt_resume_valid(interactive) is False


def test_is_pending_interrupt_resume_valid_accepts_answers_by_interrupt_id() -> None:
    state = _paused_state(**{"call-1": "intr_1"})
    session = MagicMock(name="LoopSession")
    session.get_state.return_value = state
    harness = _make_harness(_stub_native(loop_session=session))

    by_id = InteractiveInput()
    by_id.answer("intr_1", {"approved": True})
    assert harness.is_pending_interrupt_resume_valid(by_id) is True

    stale = InteractiveInput()
    stale.answer("intr_1", {"approved": True})
    stale.answer("intr_gone", {"approved": True})
    assert harness.is_pending_interrupt_resume_valid(stale) is False


def test_is_pending_interrupt_resume_valid_rejects_a_stale_single_permission_card() -> None:
    call = ToolCall(id="call-coal", type="function", name="bash", arguments="{}")
    state = ToolInterruptionState(
        ai_message=AssistantMessage(content="", tool_calls=[call]),
        iteration=0,
        interrupted_tools={
            call.id: ToolInterruptEntry(
                tool_call=call,
                interrupt_requests={
                    call.id: InterruptRequest(interrupt_id="intr-new", interrupt_kind="permission"),
                },
            ),
        },
    )
    session = MagicMock(name="LoopSession")
    session.get_state.return_value = state
    harness = _make_harness(_stub_native(loop_session=session))

    stale = InteractiveInput()
    stale.answer("intr-old", {"approved": True, "auto_confirm": True})
    assert harness.is_pending_interrupt_resume_valid(stale) is False
    assert stale.interrupt_answers == {"intr-old": {"approved": True, "auto_confirm": True}}
    current = InteractiveInput()
    current.answer("intr-new", {"approved": True})
    assert harness.is_pending_interrupt_resume_valid(current) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", [CancellationCause.CANCEL, CancellationCause.PAUSE, None])
async def test_team_stop_commits_permission_state_according_to_stop_cause(cause) -> None:
    session_id = "team-stop-checkpoint-test"
    interruption = _paused_state(call="old-card")
    interruption.interrupted_tools["call"].interrupt_requests["call"] = InterruptRequest(
        interrupt_id="old-card", interrupt_kind="permission",
    )
    state = {INTERRUPTION_KEY: interruption}
    persisted = {}

    async def commit():
        persisted.update(state)

    session = SimpleNamespace(get_state=state.get, update_state=state.update, commit=commit)
    native = _stub_native()
    native.state = HarnessState.IDLE
    native.session_id = session_id
    native._session = session
    native._st = SimpleNamespace(active=None, paused_query=None)
    native._transition = AsyncMock()

    async def stop():
        await NativeHarness._on_stop(native, _CmdStop(ack=asyncio.get_running_loop().create_future()))

    native.stop = stop
    harness = _make_harness(native)
    harness._active_agent_session = session
    if cause is not None:
        mark_cancellation_cause(session_id, cause)
    try:
        await harness.stop()
    finally:
        clear_cancellation_cause(session_id)

    assert persisted[INTERRUPTION_KEY] is (None if cause is CancellationCause.CANCEL else interruption)


@pytest.mark.asyncio
async def test_team_stop_cancel_keeps_non_permission_interrupt() -> None:
    """CANCEL must not sweep an ask_user card — only permission cards die with the turn."""
    session_id = "team-stop-non-permission-test"
    interruption = _paused_state(call="ask-1")
    interruption.interrupted_tools["call"].interrupt_requests["call"] = InterruptRequest(
        interrupt_id="ask-1", interrupt_kind="ask_user",
    )
    state = {INTERRUPTION_KEY: interruption}
    persisted = {}

    async def commit():
        persisted.update(state)

    session = SimpleNamespace(get_state=state.get, update_state=state.update, commit=commit)
    native = _stub_native()
    native.state = HarnessState.IDLE
    native.session_id = session_id
    native._session = session
    native._st = SimpleNamespace(active=None, paused_query=None)
    native._transition = AsyncMock()

    async def stop():
        await NativeHarness._on_stop(native, _CmdStop(ack=asyncio.get_running_loop().create_future()))

    native.stop = stop
    harness = _make_harness(native)
    harness._active_agent_session = session
    mark_cancellation_cause(session_id, CancellationCause.CANCEL)
    try:
        await harness.stop()
    finally:
        clear_cancellation_cause(session_id)

    assert persisted[INTERRUPTION_KEY] is interruption


@pytest.mark.asyncio
async def test_abort_marks_cancel_for_idle_permission_interrupt() -> None:
    """IDLE + a pending permission card is the zombie state itself: abort must
    mark CANCEL so the following stop() clears the orphaned card."""
    session_id = "abort-idle-permission-test"
    interruption = _paused_state(call="card-1")
    interruption.interrupted_tools["call"].interrupt_requests["call"] = InterruptRequest(
        interrupt_id="card-1", interrupt_kind="permission",
    )
    state = {INTERRUPTION_KEY: interruption}
    persisted = {}

    async def commit():
        persisted.update(state)

    session = SimpleNamespace(get_state=state.get, update_state=state.update, commit=commit)
    native = _stub_native()
    native.state = HarnessState.IDLE
    native.session_id = session_id
    native._session = session
    native._st = SimpleNamespace(
        active=None,
        paused_query=None,
        phase=HarnessState.IDLE,
        supervisor_task=object(),
    )
    native._transition = AsyncMock()
    native._control = asyncio.Queue()

    async def stop():
        await NativeHarness._on_stop(native, _CmdStop(ack=asyncio.get_running_loop().create_future()))

    native.stop = stop
    harness = _make_harness(native)
    harness._active_agent_session = session

    async def ack_commands() -> None:
        # Stand-in for the supervisor: consume control commands and resolve
        # their ack so the real abort() call can return.
        while True:
            cmd = await native._control.get()
            ack = getattr(cmd, "ack", None)
            if ack is not None and not ack.done():
                ack.set_result(None)

    responder = asyncio.create_task(ack_commands())
    try:
        await NativeHarness.abort(native)
    finally:
        responder.cancel()
    try:
        await harness.stop()
    finally:
        clear_cancellation_cause(session_id)

    assert persisted[INTERRUPTION_KEY] is None


def test_init_cwd_for_round_no_op_without_workspace() -> None:
    """Workspace is None should short-circuit init_cwd_for_round so the
    harness doesn't reach into a non-existent cwd setup.
    """
    native = _stub_native(workspace=None)
    harness = _make_harness(native)

    harness.init_cwd_for_round()


# ---------------------------------------------------------------------------
# Memory wrapper methods
# ---------------------------------------------------------------------------


def test_register_member_tools_forwards_native() -> None:
    native = _stub_native()
    harness = _make_harness(native)
    memory_manager = MagicMock(name="TeamMemoryManager")

    harness.register_member_tools(memory_manager)

    memory_manager.register_tools.assert_called_once_with(native)


@pytest.mark.asyncio
async def test_inject_member_memory_forwards_native() -> None:
    native = _stub_native()
    harness = _make_harness(native)
    memory_manager = MagicMock(name="TeamMemoryManager")
    memory_manager.load_and_inject = AsyncMock()

    await harness.inject_member_memory(memory_manager, query="hello")

    memory_manager.load_and_inject.assert_awaited_once_with(native, query="hello")
