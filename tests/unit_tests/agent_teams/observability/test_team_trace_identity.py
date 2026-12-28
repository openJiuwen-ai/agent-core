# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Team turn root, request identity, and per-turn finalize contracts."""
from __future__ import annotations

import asyncio
import contextvars
from types import SimpleNamespace
from typing import Iterator

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from openjiuwen.agent_teams.observability import (
    ObservabilityConfig,
    TeamObservabilityRail,
    finalize_team_trace,
    init_observability,
    shutdown_observability,
)
from openjiuwen.agent_teams.observability.monitor_handler import OtelTeamMonitorHandler
from openjiuwen.agent_teams.observability.span_context import (
    SESSION_MESSAGING_ROUTE_EXTRA_KEY,
    clear_team_span,
    finalize_trace,
    get_active_team_route,
    get_or_create_team_span,
    get_session_root_span,
    get_team_span,
    remove_team_span,
    resolve_team_request_identity,
)
from openjiuwen.agent_teams.observability.setup import ensure_team_root, get_config, get_tracer
from openjiuwen.agent_teams.schema.events import (
    EventMessage,
    MemberSpawnedEvent,
    TaskCreatedEvent,
)
from openjiuwen.agent_teams.schema.team import TeamRole
from openjiuwen.extensions.observability.semconv import (
    AT_AGENT_ID,
    AT_TEAM_ID,
    ENDUSER_ID,
    GEN_AI_CONVERSATION_ID,
    OJ_GATEWAY_REQUEST_ID,
    OJ_LLM_REQUEST_ID,
    OJ_REQUEST_ID,
    OJ_RUN_ID,
    OJ_SPAN_OUTPUT,
)
from openjiuwen.extensions.observability.span_context import reset_state
from openjiuwen.harness.observability.rail import AgentObservabilityRail
from openjiuwen.harness_protocol.state import HarnessState


def _route(request_id: str, *, session_id: str = "session-1", user_id: str = "user-1") -> dict:
    return {
        "extra": {
            SESSION_MESSAGING_ROUTE_EXTRA_KEY: {
                "session_id": session_id,
                "request_id": request_id,
                "user_id": user_id,
            }
        }
    }


@pytest.fixture
def exporter() -> Iterator[InMemorySpanExporter]:
    spans = InMemorySpanExporter()
    init_observability(
        ObservabilityConfig(
            enabled=True,
            service_name="team-trace-identity-test",
            sample_rate=1.0,
        ),
        span_exporter_override=spans,
    )
    try:
        yield spans
    finally:
        shutdown_observability()
        reset_state()


def _team_root(team_name: str, session_id: str, *, run_context: object | None = None):
    return get_or_create_team_span(
        team_name,
        get_tracer("openjiuwen.agent_teams.observability"),
        session_id=session_id,
        run_context=run_context,
    )


def _finished_team_span(exporter: InMemorySpanExporter, team_name: str = "alpha"):
    return next(
        span
        for span in exporter.get_finished_spans()
        if span.name == f"team.{team_name}"
    )


class _StubLeader:
    def __init__(self, team_name: str) -> None:
        self.team_name = team_name
        self.listeners: list[object] = []

    def add_event_listener(self, listener: object) -> None:
        self.listeners.append(listener)


def test_team_root_consumes_session_messaging_route(exporter: InMemorySpanExporter) -> None:
    run_context = _route("gw-request-1", session_id="session-route", user_id="admin")
    assert resolve_team_request_identity(run_context) == (
        "session-route",
        "gw-request-1",
        "admin",
    )

    root = _team_root("alpha", "session-route", run_context=run_context)
    assert root is not None
    finalize_trace("alpha", session_id="session-route")

    span = _finished_team_span(exporter)
    assert span.attributes[OJ_GATEWAY_REQUEST_ID] == "gw-request-1"
    assert span.attributes[OJ_REQUEST_ID] == "gw-request-1"
    assert span.attributes[OJ_RUN_ID] == "gw-request-1"
    assert span.attributes[ENDUSER_ID] == "admin"
    assert span.attributes[GEN_AI_CONVERSATION_ID] == "session-route"


def test_finalize_does_not_close_another_teams_session_root(
    exporter: InMemorySpanExporter,
) -> None:
    root = _team_root("alpha", "session-shared")
    assert root is not None

    other = ensure_team_root("beta", session_id="session-shared", rotate=True)

    assert other is root
    assert root.is_recording()
    assert finalize_trace("beta", session_id="session-shared") is None
    assert root.is_recording()
    finalize_trace("alpha", session_id="session-shared")
    assert not root.is_recording()


def test_finalize_trace_accepts_non_recording_expected_span(
    exporter: InMemorySpanExporter,
) -> None:
    from opentelemetry.trace import INVALID_SPAN_CONTEXT, NonRecordingSpan

    span = NonRecordingSpan(INVALID_SPAN_CONTEXT)
    assert (
        finalize_trace("alpha", session_id="session-non-recording", expected_span=span)
        is span
    )
    assert get_session_root_span("session-non-recording") is None


def test_team_root_without_route_does_not_inherit_a_previous_turn(
    exporter: InMemorySpanExporter,
) -> None:
    first = _team_root("alpha", "session-orphan", run_context=_route("gw-request-old", session_id="session-orphan"))
    finalize_trace("alpha", session_id="session-orphan")
    second = _team_root("alpha", "session-orphan")
    finalize_trace("alpha", session_id="session-orphan")

    assert first is not second
    assert second is not None
    roots = [s for s in exporter.get_finished_spans() if s.name == "team.alpha"]
    assert len(roots) == 2
    first_attrs = next(s for s in roots if s.context.span_id == first.context.span_id).attributes
    second_attrs = next(s for s in roots if s.context.span_id == second.context.span_id).attributes
    assert first_attrs[OJ_GATEWAY_REQUEST_ID] == "gw-request-old"
    assert OJ_GATEWAY_REQUEST_ID not in second_attrs
    assert OJ_REQUEST_ID not in second_attrs
    assert ENDUSER_ID not in second_attrs


def test_clear_team_span_forgets_the_roots_active_route(
    exporter: InMemorySpanExporter,
) -> None:
    root = _team_root(
        "alpha",
        "session-clear-route",
        run_context=_route("gw-clear-route", session_id="session-clear-route", user_id="admin"),
    )
    assert root is not None
    assert get_active_team_route("alpha", "session-clear-route") == ("gw-clear-route", "admin")

    clear_team_span()

    assert get_active_team_route("alpha", "session-clear-route") == ("", "")
    if root.is_recording():
        root.end()


def test_remove_team_span_forgets_only_the_removed_roots_route(
    exporter: InMemorySpanExporter,
) -> None:
    first = _team_root(
        "alpha",
        "session-remove-a",
        run_context=_route("gw-remove-a", session_id="session-remove-a"),
    )
    second = _team_root(
        "alpha",
        "session-remove-b",
        run_context=_route("gw-remove-b", session_id="session-remove-b"),
    )
    assert first is not None and second is not None

    removed = remove_team_span("alpha")

    assert removed is second
    assert get_active_team_route("alpha", "session-remove-b") == ("", "")
    assert get_active_team_route("alpha", "session-remove-a") == ("gw-remove-a", "user-1")
    finalize_trace("alpha", session_id="session-remove-a")
    if second.is_recording():
        second.end()


def test_rotate_without_session_id_forgets_the_previous_route(
    exporter: InMemorySpanExporter,
) -> None:
    from openjiuwen.agent_teams.context import reset_session_id, set_session_id

    token = set_session_id("")
    try:
        first = _team_root(
            "alpha",
            "session-rotate-route",
            run_context=_route("gw-rotate-old", session_id="session-rotate-route"),
        )
        assert first is not None
        assert get_active_team_route("alpha", "session-rotate-route") == ("gw-rotate-old", "user-1")

        second = ensure_team_root("alpha", rotate=True)

        assert second is not None and second is not first
        assert get_active_team_route("alpha", "session-rotate-route") == ("", "")
        finalize_trace("alpha", session_id="session-rotate-route")
    finally:
        reset_session_id(token)


@pytest.mark.asyncio
async def test_finalize_trace_resolves_root_from_another_task(
    exporter: InMemorySpanExporter,
) -> None:
    root = _team_root("alpha", "session-cross-task")
    assert root is not None and root.is_recording()

    async def _finalize_in_fresh_context():
        return finalize_trace("alpha", session_id="session-cross-task")

    ended = await asyncio.create_task(
        _finalize_in_fresh_context(),
        context=contextvars.Context(),
    )

    assert ended is root
    assert not root.is_recording()
    assert get_session_root_span("session-cross-task") is None
    assert get_team_span(session_id="session-cross-task") is None
    assert exporter.get_finished_spans()


@pytest.mark.asyncio
async def test_runner_attach_consumes_route_and_rotates_turns(
    exporter: InMemorySpanExporter,
) -> None:
    from openjiuwen.core.runner.team_runner import _TeamRunnerMixin

    stub = _StubLeader("alpha")
    first_context = _route("gw-first", session_id="session-turn", user_id="admin")
    second_context = _route("gw-second", session_id="session-turn", user_id="admin")

    _TeamRunnerMixin._maybe_attach_observability(
        stub,
        "session-turn",
        run_context=first_context,
        rotate=True,
    )
    first_root = get_team_span(session_id="session-turn")
    assert first_root is not None
    assert first_root.attributes[OJ_GATEWAY_REQUEST_ID] == "gw-first"

    _TeamRunnerMixin._maybe_attach_observability(
        stub,
        "session-turn",
        run_context=second_context,
        rotate=True,
    )
    second_root = get_team_span(session_id="session-turn")
    assert second_root is not None
    assert second_root is not first_root
    assert second_root.attributes[OJ_GATEWAY_REQUEST_ID] == "gw-second"
    assert second_root.context.trace_id != first_root.context.trace_id
    assert not first_root.is_recording()

    _TeamRunnerMixin._maybe_finalize_trace("alpha", session_id="session-turn")

    roots = [s for s in exporter.get_finished_spans() if s.name == "team.alpha"]
    assert {s.attributes.get(OJ_GATEWAY_REQUEST_ID) for s in roots} == {
        "gw-first",
        "gw-second",
    }


@pytest.mark.asyncio
async def test_rejected_concurrent_run_does_not_finalize_the_active_root(
    exporter: InMemorySpanExporter,
) -> None:
    from contextlib import contextmanager

    from openjiuwen.agent_teams.runtime.dispatch import RunAction, RunActionKind
    from openjiuwen.agent_teams.runtime.manager import TeamRuntimeActivation
    from openjiuwen.core.runner.team_runner import _TeamRunnerMixin

    active_root = _team_root(
        "alpha",
        "session-reject",
        run_context=_route("gw-active", session_id="session-reject"),
    )
    assert active_root is not None

    class _Manager:
        async def activate(self, *_args, **_kwargs):
            return TeamRuntimeActivation(
                agent=None,
                session=SimpleNamespace(
                    get_session_id=lambda: "session-reject",
                    post_run=lambda: asyncio.sleep(0),
                ),
                action=RunAction(kind=RunActionKind.REJECT_RUNNING, require_spec=False),
            )

        async def finalize(self, **_kwargs):
            return None

        class _Pool:
            async def get(self, _team_name):
                return None

        pool = _Pool()

    class _Runner(_TeamRunnerMixin):
        _team_runtime_manager = _Manager()

        async def _resolve_team_agent_spec(self, *_args, **_kwargs):
            return SimpleNamespace(team_name="alpha")

        @contextmanager
        def _root_task_group_scope(self):
            yield

    result = await _Runner().run_agent_team("spec", {"query": "x"}, session="session-reject")

    assert result is None
    assert active_root.is_recording()
    assert get_team_span(session_id="session-reject") is active_root
    finalize_trace("alpha", session_id="session-reject")


@pytest.mark.asyncio
async def test_interact_rotates_only_when_a_new_turn_starts(
    exporter: InMemorySpanExporter,
) -> None:
    from openjiuwen.core.runner.team_runner import _TeamRunnerMixin

    class _Pool:
        def __init__(self, entry: SimpleNamespace) -> None:
            self.entry = entry

        async def get(self, team_name: str):
            if team_name == self.entry.team_name:
                return self.entry
            return None

    class _Manager:
        def __init__(self, entry: SimpleNamespace) -> None:
            self.pool = _Pool(entry)

    class _Runner(_TeamRunnerMixin):
        def __init__(self, entry: SimpleNamespace) -> None:
            self.entry = entry

        def _get_team_runtime_manager(self):
            return _Manager(self.entry)

    leader = _StubLeader("alpha")
    leader.harness = SimpleNamespace(state=HarnessState.IDLE)
    entry = SimpleNamespace(team_name="alpha", current_session_id="session-interact", agent=leader)
    runner = _Runner(entry)

    await runner._maybe_attach_interact_observability(
        team_name="alpha",
        session_id="session-interact",
        run_context=_route("gw-turn-1", session_id="session-interact"),
    )
    first_root = get_team_span(session_id="session-interact")
    assert first_root is not None
    assert first_root.attributes[OJ_GATEWAY_REQUEST_ID] == "gw-turn-1"

    leader.harness.state = HarnessState.RUNNING
    await runner._maybe_attach_interact_observability(
        team_name="alpha",
        session_id="session-interact",
        run_context=_route("gw-steer-1", session_id="session-interact"),
    )
    assert get_team_span(session_id="session-interact") is first_root

    leader.harness.state = HarnessState.IDLE
    # A busy teammate, pending interrupt, or active background run keeps the
    # live turn root: a follow-up is not a clean turn boundary yet.
    leader.state = SimpleNamespace(member_registry=SimpleNamespace(is_idle=lambda: False))
    await runner._maybe_attach_interact_observability(
        team_name="alpha",
        session_id="session-interact",
        run_context=_route("gw-teammate-busy", session_id="session-interact"),
    )
    assert get_team_span(session_id="session-interact") is first_root

    leader.state = SimpleNamespace(member_registry=SimpleNamespace(is_idle=lambda: True))
    leader.has_pending_interrupt = lambda: True
    await runner._maybe_attach_interact_observability(
        team_name="alpha",
        session_id="session-interact",
        run_context=_route("gw-hitl-answer", session_id="session-interact"),
    )
    assert get_team_span(session_id="session-interact") is first_root
    del leader.has_pending_interrupt

    await runner._maybe_attach_interact_observability(
        team_name="alpha",
        session_id="session-interact",
        run_context=_route("gw-turn-2", session_id="session-interact"),
    )
    second_root = get_team_span(session_id="session-interact")
    assert second_root is not None and second_root is not first_root
    assert second_root.attributes[OJ_GATEWAY_REQUEST_ID] == "gw-turn-2"
    assert not first_root.is_recording()

    finalize_team_trace("alpha", session_id="session-interact")
    roots = [s for s in exporter.get_finished_spans() if s.name == "team.alpha"]
    assert len(roots) == 2


@pytest.mark.asyncio
async def test_failed_interact_cleans_up_a_newly_created_root(
    exporter: InMemorySpanExporter,
) -> None:
    from openjiuwen.agent_teams.interaction.payload import DeliverResult
    from openjiuwen.core.runner.team_runner import _TeamRunnerMixin

    class _Pool:
        def __init__(self, entry: SimpleNamespace) -> None:
            self.entry = entry

        async def get(self, team_name: str):
            return self.entry if team_name == "alpha" else None

    class _Manager:
        def __init__(self, entry: SimpleNamespace) -> None:
            self.pool = _Pool(entry)

        async def interact(self, *_args, **_kwargs):
            return DeliverResult.failure("gate_closed")

    class _Runner(_TeamRunnerMixin):
        def __init__(self, entry: SimpleNamespace) -> None:
            self.entry = entry

        def _get_team_runtime_manager(self):
            return _Manager(self.entry)

    leader = _StubLeader("alpha")
    leader.harness = SimpleNamespace(state=HarnessState.IDLE)
    entry = SimpleNamespace(team_name="alpha", current_session_id="session-fail", agent=leader)
    runner = _Runner(entry)

    result = await runner.interact_agent_team(
        "hello",
        team_name="alpha",
        session_id="session-fail",
        run_context=_route("gw-fail-1", session_id="session-fail"),
    )

    assert not result.ok
    assert get_team_span(session_id="session-fail") is None


@pytest.mark.asyncio
async def test_team_rail_resolves_native_harness_leader_and_stamps_output(
    exporter: InMemorySpanExporter,
) -> None:
    from openjiuwen.agent_teams.harness.turn import MemberTurn
    from openjiuwen.core.single_agent.rail.base import (
        AgentCallbackContext,
        TaskIterationInputs,
    )

    backend = SimpleNamespace(team_name="alpha")
    build_context = SimpleNamespace(
        role="leader",
        member_name="leader",
        extras={"team.team_backend": backend},
    )
    active_round = SimpleNamespace(turn=MemberTurn("turn-1", 1), turn_opened=True)
    agent = SimpleNamespace(
        build_context=build_context,
        member_name="leader",
        card=SimpleNamespace(name="leader-display", id="leader-card"),
        active_round=active_round,
    )
    session = SimpleNamespace(get_session_id=lambda: "session-rail")
    run_context = _route("gw-rail-1", session_id="session-rail")
    root = ensure_team_root(
        "alpha",
        session_id="session-rail",
        run_context=run_context,
    )
    assert root is not None

    ctx = AgentCallbackContext(
        agent=agent,
        inputs=TaskIterationInputs(
            iteration=1,
            query="hello",
            loop_event=None,
            run_context=run_context,
        ),
        session=session,
    )
    team_rail = TeamObservabilityRail()
    agent_rail = AgentObservabilityRail()
    await team_rail.before_task_iteration(ctx)
    await agent_rail.before_task_iteration(ctx)
    ctx.inputs.result = "done"
    await team_rail.after_task_iteration(ctx)
    await agent_rail.after_task_iteration(ctx)

    assert root.attributes[OJ_SPAN_OUTPUT] == "done"
    finalize_team_trace("alpha", session_id="session-rail")

    agent_span = next(s for s in exporter.get_finished_spans() if s.name == "agent.leader.task_iteration.1")
    assert agent_span.attributes[AT_TEAM_ID] == "alpha"
    assert agent_span.attributes[AT_AGENT_ID] == "alpha_leader"
    assert agent_span.attributes[OJ_GATEWAY_REQUEST_ID] == "gw-rail-1"
    assert agent_span.parent is not None
    assert agent_span.parent.span_id == root.context.span_id


@pytest.mark.asyncio
async def test_team_rail_stamps_new_turn_identity_on_a_shared_active_root(
    exporter: InMemorySpanExporter,
) -> None:
    from openjiuwen.agent_teams.harness.turn import MemberTurn
    from openjiuwen.core.single_agent.rail.base import (
        AgentCallbackContext,
        TaskIterationInputs,
    )

    root = _team_root(
        "alpha",
        "session-overlap",
        run_context=_route("gw-turn-1", session_id="session-overlap", user_id="user-1"),
    )
    assert root is not None
    build_context = SimpleNamespace(
        role="leader",
        member_name="leader",
        extras={"team.team_backend": SimpleNamespace(team_name="alpha")},
    )
    agent = SimpleNamespace(
        build_context=build_context,
        member_name="leader",
        card=SimpleNamespace(name="leader-display", id="leader-card"),
        active_round=SimpleNamespace(turn=MemberTurn("turn-2", 2), turn_opened=True),
    )
    ctx = AgentCallbackContext(
        agent=agent,
        inputs=TaskIterationInputs(
            iteration=1,
            query="follow-up",
            loop_event=None,
            run_context=_route("gw-turn-2", session_id="session-overlap", user_id="user-2"),
        ),
        session=SimpleNamespace(get_session_id=lambda: "session-overlap"),
    )
    team_rail = TeamObservabilityRail()
    agent_rail = AgentObservabilityRail()
    await team_rail.before_task_iteration(ctx)
    await agent_rail.before_task_iteration(ctx)
    step_ctx = AgentCallbackContext(
        agent=agent,
        inputs=SimpleNamespace(react_iteration=1),
        session=ctx.session,
    )
    await agent_rail.before_model_call(step_ctx)
    await agent_rail.after_react_iteration(step_ctx)
    await team_rail.after_task_iteration(ctx)
    await agent_rail.after_task_iteration(ctx)

    agent_span = next(
        s for s in exporter.get_finished_spans() if s.name == "agent.leader.task_iteration.1"
    )
    assert agent_span.context.trace_id == root.context.trace_id
    assert agent_span.attributes[OJ_GATEWAY_REQUEST_ID] == "gw-turn-2"
    assert agent_span.attributes[OJ_REQUEST_ID] == "gw-turn-2"
    assert agent_span.attributes[OJ_RUN_ID] == "gw-turn-2"
    assert agent_span.attributes[ENDUSER_ID] == "user-2"
    assert agent_span.attributes[AT_TEAM_ID] == "alpha"

    step_span = next(
        s for s in exporter.get_finished_spans() if s.name == "agent.leader.react_iteration.1"
    )
    assert step_span.attributes[OJ_GATEWAY_REQUEST_ID] == "gw-turn-2"
    assert step_span.attributes[OJ_REQUEST_ID] == "gw-turn-2"
    assert step_span.attributes[OJ_RUN_ID] == "gw-turn-2"
    assert step_span.attributes[ENDUSER_ID] == "user-2"

    teammate = SimpleNamespace(
        build_context=SimpleNamespace(
            role="teammate",
            member_name="worker",
            extras={"team.team_backend": SimpleNamespace(team_name="alpha")},
        ),
        member_name="worker",
        card=SimpleNamespace(name="worker", id="worker-card"),
        active_round=None,
    )
    teammate_ctx = AgentCallbackContext(
        agent=teammate,
        inputs=TaskIterationInputs(
            iteration=1,
            query="task",
            loop_event=None,
            run_context=None,
        ),
        session=ctx.session,
    )
    await team_rail.before_task_iteration(teammate_ctx)
    await agent_rail.before_task_iteration(teammate_ctx)
    await team_rail.after_task_iteration(teammate_ctx)
    await agent_rail.after_task_iteration(teammate_ctx)
    teammate_span = next(
        s for s in exporter.get_finished_spans() if s.name == "agent.worker.task_iteration.1"
    )
    assert teammate_span.attributes[OJ_GATEWAY_REQUEST_ID] == "gw-turn-2"
    assert teammate_span.attributes[OJ_REQUEST_ID] == "gw-turn-2"
    assert teammate_span.attributes[ENDUSER_ID] == "user-2"
    finalize_trace("alpha", session_id="session-overlap")
    assert get_active_team_route("alpha", "session-overlap") == ("", "")


@pytest.mark.asyncio
async def test_team_rail_opens_a_root_for_background_work(
    exporter: InMemorySpanExporter,
) -> None:
    from openjiuwen.core.single_agent.rail.base import (
        AgentCallbackContext,
        TaskIterationInputs,
    )

    backend = SimpleNamespace(team_name="alpha")
    build_context = SimpleNamespace(
        role="leader",
        member_name="leader",
        extras={"team.team_backend": backend},
    )
    agent = SimpleNamespace(
        build_context=build_context,
        member_name="leader",
        card=SimpleNamespace(name="leader-display", id="leader-card"),
        active_round=None,
    )
    session = SimpleNamespace(get_session_id=lambda: "session-background")
    run_context = _route("gw-background-1", session_id="session-background")
    ctx = AgentCallbackContext(
        agent=agent,
        inputs=TaskIterationInputs(
            iteration=1,
            query="wake",
            loop_event=None,
            run_context=run_context,
        ),
        session=session,
    )

    rail = TeamObservabilityRail()
    await rail.before_task_iteration(ctx)

    root = get_team_span(session_id="session-background")
    assert root is not None
    assert root.attributes[AT_TEAM_ID] == "alpha"
    assert root.attributes[OJ_GATEWAY_REQUEST_ID] == "gw-background-1"
    finalize_team_trace("alpha", session_id="session-background")


@pytest.mark.asyncio
async def test_llm_span_splits_internal_call_id_from_external_request_id(
    exporter: InMemorySpanExporter,
) -> None:
    from openjiuwen.core.foundation.llm import AssistantMessage
    from openjiuwen.core.foundation.llm.call_scope import LlmCallScope
    from openjiuwen.core.runner import Runner
    from openjiuwen.core.runner.callback.events import LLMCallEvents, ToolCallEvents

    run_context = _route("gw-llm-1", session_id="session-llm")
    root = _team_root("alpha", "session-llm", run_context=run_context)
    assert root is not None
    framework = Runner.callback_framework

    with LlmCallScope("call-id-1"):
        await framework.trigger(
            LLMCallEvents.LLM_INVOKE_INPUT,
            messages=[{"role": "user", "content": "hello"}],
            model="fake-model",
        )
        await framework.trigger(
            LLMCallEvents.LLM_INVOKE_OUTPUT,
            result=AssistantMessage(content="done", finish_reason="stop"),
        )
    await framework.trigger(
        ToolCallEvents.TOOL_CALL_STARTED,
        tool_name="shell",
        tool_id="tool-1",
        inputs={"command": "echo hi"},
    )
    await framework.trigger(
        ToolCallEvents.TOOL_CALL_FINISHED,
        tool_name="shell",
        tool_id="tool-1",
        result="hi",
    )
    finalize_trace("alpha", session_id="session-llm")

    llm_span = next(s for s in exporter.get_finished_spans() if s.name == "chat fake-model")
    assert llm_span.attributes[OJ_REQUEST_ID] == "call-id-1"
    assert llm_span.attributes[OJ_LLM_REQUEST_ID] == "call-id-1"
    assert llm_span.attributes[OJ_GATEWAY_REQUEST_ID] == "gw-llm-1"
    assert llm_span.attributes[GEN_AI_CONVERSATION_ID] == "session-llm"

    tool_span = next(s for s in exporter.get_finished_spans() if s.name == "execute_tool shell")
    assert tool_span.attributes[OJ_GATEWAY_REQUEST_ID] == "gw-llm-1"
    assert tool_span.attributes[OJ_REQUEST_ID] == "gw-llm-1"
    assert tool_span.attributes[GEN_AI_CONVERSATION_ID] == "session-llm"


@pytest.mark.asyncio
async def test_llm_span_keeps_external_id_from_legacy_root_request_id(
    exporter: InMemorySpanExporter,
) -> None:
    from openjiuwen.core.foundation.llm import AssistantMessage
    from openjiuwen.core.foundation.llm.call_scope import LlmCallScope
    from openjiuwen.core.runner import Runner
    from openjiuwen.core.runner.callback.events import LLMCallEvents

    root = _team_root("alpha", "session-legacy")
    assert root is not None
    root.set_attribute(OJ_REQUEST_ID, "legacy-external-1")
    framework = Runner.callback_framework

    with LlmCallScope("call-legacy-1"):
        await framework.trigger(
            LLMCallEvents.LLM_INVOKE_INPUT,
            messages=[{"role": "user", "content": "hello"}],
            model="legacy-model",
        )
        await framework.trigger(
            LLMCallEvents.LLM_INVOKE_OUTPUT,
            result=AssistantMessage(content="done", finish_reason="stop"),
        )
    finalize_trace("alpha", session_id="session-legacy")

    llm_span = next(s for s in exporter.get_finished_spans() if s.name == "chat legacy-model")
    assert llm_span.attributes[OJ_REQUEST_ID] == "call-legacy-1"
    assert llm_span.attributes[OJ_LLM_REQUEST_ID] == "call-legacy-1"
    assert llm_span.attributes[OJ_GATEWAY_REQUEST_ID] == "legacy-external-1"


def test_llm_identity_restore_keeps_propagated_request_and_enduser(
    exporter: InMemorySpanExporter,
) -> None:
    from openjiuwen.extensions.observability.callback_handler import OtelCallbackHandler
    from openjiuwen.extensions.observability.span_context import LlmSpanState

    span = get_tracer("test").start_span("chat legacy")
    state = LlmSpanState(
        span=span,
        start_ns=0,
        propagated_request_id="legacy-req-1",
        gateway_request_id="legacy-req-1",
        enduser_id="admin",
    )
    OtelCallbackHandler._stamp_llm_semantic_identity(state)

    assert span.attributes[OJ_REQUEST_ID] == "legacy-req-1"
    assert span.attributes[OJ_GATEWAY_REQUEST_ID] == "legacy-req-1"
    assert span.attributes[ENDUSER_ID] == "admin"
    span.end()
    exporter.clear()


@pytest.mark.asyncio
async def test_monitor_team_events_copy_root_identity(exporter: InMemorySpanExporter) -> None:
    run_context = _route("gw-event-1", session_id="session-event", user_id="sogo")
    _team_root("alpha", "session-event", run_context=run_context)
    handler = OtelTeamMonitorHandler(get_config(), tracer=get_tracer("test.monitor"))

    await handler(
        EventMessage.from_event(MemberSpawnedEvent(team_name="alpha", member_name="alice")),
    )
    finalize_trace("alpha", session_id="session-event")

    event_span = next(s for s in exporter.get_finished_spans() if s.name == "member.alice.spawned")
    assert event_span.attributes[OJ_GATEWAY_REQUEST_ID] == "gw-event-1"
    assert event_span.attributes[OJ_REQUEST_ID] == "gw-event-1"
    assert event_span.attributes[ENDUSER_ID] == "sogo"
    assert event_span.attributes[GEN_AI_CONVERSATION_ID] == "session-event"


@pytest.mark.asyncio
async def test_finalize_team_trace_closes_root_and_task_spans_from_another_task(
    exporter: InMemorySpanExporter,
) -> None:
    run_context = _route("gw-task-1", session_id="session-task")
    root = _team_root("alpha", "session-task", run_context=run_context)
    assert root is not None
    from openjiuwen.agent_teams.observability import setup as obs_setup

    handler = obs_setup._monitor_handler
    assert handler is not None
    await handler(
        EventMessage.from_event(
            TaskCreatedEvent(team_name="alpha", task_id="t1", status="open"),
        )
    )
    assert "t1" in handler._task_spans

    async def _finalize_in_fresh_context():
        finalize_team_trace("alpha", session_id="session-task")

    await asyncio.create_task(
        _finalize_in_fresh_context(),
        context=contextvars.Context(),
    )

    assert not root.is_recording()
    assert handler._task_spans == {}
    names = {s.name for s in exporter.get_finished_spans()}
    assert "team.alpha" in names
    assert "task.t1" in names
    assert "task.t1.created" in names


def test_output_text_unwraps_team_chunks_and_result_mappings() -> None:
    from openjiuwen.extensions.observability.output_text import extract_output_text

    chunk = SimpleNamespace(
        type="answer",
        payload={"output": "leader answer", "result_type": "answer"},
    )
    assert extract_output_text(chunk) == "leader answer"
    assert extract_output_text({"result_type": "answer", "output": "second answer"}) == "second answer"
    assert extract_output_text(SimpleNamespace(content="message answer")) == "message answer"
    assert extract_output_text("plain") == "plain"


def test_lightweight_interact_payloads_do_not_open_a_turn_root() -> None:
    from openjiuwen.core.runner.team_runner import _interact_skips_turn_root

    assert _interact_skips_turn_root({"type": "team.external_event"})
    assert not _interact_skips_turn_root("hello")
    assert not _interact_skips_turn_root({"query": "hello"})


def test_team_idle_closes_the_turn_root(exporter: InMemorySpanExporter) -> None:
    from openjiuwen.agent_teams.agent.team_agent import TeamAgent

    run_context = _route("gw-idle-1", session_id="session-idle")
    root = _team_root("alpha", "session-idle", run_context=run_context)
    assert root is not None and root.is_recording()
    stub = SimpleNamespace(
        role=TeamRole.LEADER,
        team_name="alpha",
        session_id="session-idle",
        background_task_controller=None,
        _member_name=lambda: "leader",
    )

    TeamAgent._on_team_idle_observability(stub)

    assert not root.is_recording()
    assert get_team_span(session_id="session-idle") is None
    assert _finished_team_span(exporter).attributes[OJ_GATEWAY_REQUEST_ID] == "gw-idle-1"


def test_team_idle_keeps_the_root_while_background_runs_are_active(
    exporter: InMemorySpanExporter,
) -> None:
    from openjiuwen.agent_teams.agent.team_agent import TeamAgent

    root = _team_root("alpha", "session-bg", run_context=_route("gw-bg-1", session_id="session-bg"))
    assert root is not None
    stub = SimpleNamespace(
        role=TeamRole.LEADER,
        team_name="alpha",
        session_id="session-bg",
        background_task_controller=SimpleNamespace(has_active_runs=lambda: True),
        _member_name=lambda: "leader",
    )

    TeamAgent._on_team_idle_observability(stub)

    assert root.is_recording()
    assert get_team_span(session_id="session-bg") is root


def test_team_idle_keeps_the_root_while_permission_interrupt_is_pending(
    exporter: InMemorySpanExporter,
) -> None:
    from openjiuwen.agent_teams.agent.team_agent import TeamAgent

    root = _team_root("alpha", "session-hitl", run_context=_route("gw-hitl-1", session_id="session-hitl"))
    assert root is not None
    stub = SimpleNamespace(
        role=TeamRole.LEADER,
        team_name="alpha",
        session_id="session-hitl",
        has_pending_interrupt=lambda: True,
        background_task_controller=None,
        _member_name=lambda: "leader",
    )

    TeamAgent._on_team_idle_observability(stub)

    assert root.is_recording()
    assert get_team_span(session_id="session-hitl") is root
