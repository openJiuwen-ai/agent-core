# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for the unified online evolution manager and its core components."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from openjiuwen.agent_evolving.trajectory.model import Trajectory
from openjiuwen.agent_evolving.trajectory.processor import TrajectorySpanProcessor
from openjiuwen.agent_evolving.trajectory.schema import TRAJECTORY_ID
from openjiuwen.core.foundation.llm.call_scope import is_llm_observation_suppressed
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.foundation.tool import ToolCard, ToolExposure
from openjiuwen.core.runner.callback import AbortError
from openjiuwen.core.single_agent.interrupt.exception import ToolInterruptException
from openjiuwen.core.single_agent.rail.base import (
    AgentCallbackContext,
    InvokeInputs,
    ToolCallInputs,
)
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.harness.prompts.builder import PromptMode, SystemPromptBuilder
from openjiuwen.harness.prompts.sections import SectionName
from openjiuwen.harness.rails.evolution import (
    EvolutionInterruptRail,
    EvolutionInterruptSpec,
    EvolutionManager,
    EvolutionModule,
    ExplicitTriggerRequest,
    ExplicitTriggerResult,
    FixedIntervalTriggerGate,
    HistoryAttachmentContribution,
    InteractionMode,
    MaintenanceContext,
    ModuleBindingContext,
    ModuleRoutingProfile,
    ModuleTriggerSignal,
    NO_USER_OUTPUT_SENTINEL,
    SharedTrajectoryHub,
    SignalUnionTriggerGate,
    SilentTaskRunner,
    ToolRegistration,
    TrajectoryViewKind,
    TurnSignalSummary,
    UNIFIED_EVOLUTION_FOLLOW_UP_TAG,
    UnifiedEvolutionRail,
    UnifiedTriggerGate,
    configure_unified_evolution_runtime,
    unconfigure_unified_evolution,
)
from openjiuwen.harness.schema.config import SubAgentConfig


def _make_trajectory(span_id: str, tool_name: str = "bash", *, failed: bool = False) -> Trajectory:
    span = {
        "traceId": "0" * 31 + "1",
        "spanId": span_id,
        "name": f"tool.{tool_name}",
        "startTimeUnixNano": "1000",
        "endTimeUnixNano": "2000",
        "attributes": [
            {"key": "gen_ai.operation.name", "value": {"stringValue": "execute_tool"}},
            {"key": "gen_ai.tool.name", "value": {"stringValue": tool_name}},
            {
                "key": "gen_ai.tool.call.result",
                "value": {"stringValue": '{"success": false}' if failed else '{"success": true}'},
            },
        ],
    }
    if failed:
        span["status"] = {"code": 2}
    return Trajectory.from_otlp(
        {
            "resourceSpans": [
                {
                    "resource": {
                        "attributes": [
                            {"key": TRAJECTORY_ID, "value": {"stringValue": f"traj-{span_id}"}},
                        ]
                    },
                    "scopeSpans": [{"spans": [span]}],
                }
            ]
        }
    )


class _FakeTool:
    def __init__(self, name: str) -> None:
        self.card = ToolCard(id=f"tool_{name}", name=name, description=f"fake {name}")


class _FakeAbilityManager:
    def __init__(self) -> None:
        self._items: dict[str, tuple[Any, Any]] = {}

    def add_ability(self, card: Any, tool: Any) -> None:
        self._items[card.name] = (card, tool)

    def remove_ability(self, name: str) -> None:
        self._items.pop(name, None)

    def get(self, name: str) -> Any:
        entry = self._items.get(name)
        return entry[0] if entry is not None else None

    def names(self) -> set[str]:
        return set(self._items.keys())


class _FakeLoopController:
    def __init__(self) -> None:
        self.follow_ups: list[str] = []

    def enqueue_follow_up(self, msg: str) -> None:
        self.follow_ups.append(msg)


class _FakeAgent:
    def __init__(self, *, language: str = "cn") -> None:
        self.card = AgentCard(id="agent-1", name="main")
        self.ability_manager = _FakeAbilityManager()
        self.deep_config = SimpleNamespace(subagents=[])
        self.system_prompt_builder = SystemPromptBuilder(language=language, mode=PromptMode.FULL)
        self._loop_controller = _FakeLoopController()
        self._pending_rails: list[Any] = []
        self._registered_rails: list[Any] = []
        self.is_invoke_active = False

    def add_rail(self, rail: Any) -> None:
        self._pending_rails.append(rail)

    async def register_rail(self, rail: Any) -> None:
        rail.init(self)
        self._registered_rails.append(rail)

    def find_rails_by_type(self, rail_types: tuple[type, ...]) -> list[Any]:
        all_rails = [*self._registered_rails, *self._pending_rails]
        return [r for r in all_rails if isinstance(r, rail_types)]

    def strip_rails_by_type(self, rail_types: tuple[type, ...]) -> int:
        before = len(self._registered_rails) + len(self._pending_rails)
        removed = [r for r in self._registered_rails if isinstance(r, rail_types)]
        for rail in removed:
            rail.uninit(self)
        self._registered_rails = [r for r in self._registered_rails if not isinstance(r, rail_types)]
        self._pending_rails = [r for r in self._pending_rails if not isinstance(r, rail_types)]
        after = len(self._registered_rails) + len(self._pending_rails)
        return before - after


class _FakeSilentEvolutionModule(EvolutionModule):
    """Test double simulating a SILENT_EXECUTE module (e.g. TTSE) with subagent, tools, dream, explicit trigger."""

    def __init__(self, module_id: str = "fake_silent", *, should_signal: bool = False) -> None:
        self._module_id = module_id
        self._should_signal = should_signal
        self.maintenance_ticks: list[int] = []
        self.explicit_requests: list[ExplicitTriggerRequest] = []
        self.closed = False
        self.language = "cn"
        self.auto_save = False
        self.model_updates: list[str] = []

    @property
    def module_id(self) -> str:
        return self._module_id

    @property
    def interaction_mode(self) -> InteractionMode:
        return InteractionMode.SILENT_EXECUTE

    @property
    def required_trajectory_view(self) -> TrajectoryViewKind:
        return TrajectoryViewKind.INVOKE_LOCAL

    def get_routing_profile(self, language: str = "cn") -> ModuleRoutingProfile:
        return ModuleRoutingProfile(
            module_id=self._module_id,
            display_name="Fake Silent",
            interaction_mode=InteractionMode.SILENT_EXECUTE,
            scope_summary="Capture cross-skill facts and tips silently.",
            when_to_trigger="Substantive task with reusable insight.",
            when_to_skip="Casual chat.",
            action_instruction=f"Call dispatch_{self._module_id} directly.",
            dispatch_tool_name=f"dispatch_{self._module_id}",
            priority=40,
        )

    def get_tools(self, context: ModuleBindingContext):
        del context
        return (
            ToolRegistration(
                tool=_FakeTool(f"consult_{self._module_id}"),
                direct_exposure=True,
                internal_silent=False,
            ),
            ToolRegistration(
                tool=_FakeTool(f"dispatch_{self._module_id}"),
                direct_exposure=True,
                internal_silent=True,
            ),
        )

    def get_subagents(self, context: ModuleBindingContext):
        del context
        return (
            SubAgentConfig(
                agent_card=AgentCard(name=f"{self._module_id}_evolver", description="silent evolver"),
                system_prompt="silent prompt",
                tools=[],
                rails=[],
            ),
        )

    def evaluate_trigger_signal(self, summary: TurnSignalSummary) -> ModuleTriggerSignal:
        del summary
        return ModuleTriggerSignal(
            module_id=self._module_id,
            should_trigger=self._should_signal,
            reason="fake_signal" if self._should_signal else "",
        )

    async def on_maintenance_tick(self, maint_ctx: MaintenanceContext) -> None:
        self.maintenance_ticks.append(maint_ctx.turn_index)

    async def on_explicit_trigger(self, request: ExplicitTriggerRequest) -> ExplicitTriggerResult:
        self.explicit_requests.append(request)
        return ExplicitTriggerResult(
            accepted=True,
            status="completed",
            data={"execution_mode": request.execution_mode, "action": request.action},
        )

    def on_model_update(self, llm, model: str) -> None:
        del llm
        self.model_updates.append(model)

    def on_language_update(self, language: str) -> None:
        self.language = language

    def on_auto_save_update(self, auto_save: bool) -> None:
        self.auto_save = auto_save

    async def aclose(self, *, timeout: float = 30.0, grace_timeout: float = 5.0) -> None:
        del timeout, grace_timeout
        self.closed = True


class _FakeAskModule(EvolutionModule):
    def __init__(self, module_id: str = "fake_ask", *, should_signal: bool = False) -> None:
        self._module_id = module_id
        self._should_signal = should_signal

    @property
    def module_id(self) -> str:
        return self._module_id

    @property
    def interaction_mode(self) -> InteractionMode:
        return InteractionMode.ASK_BEFORE_RUN

    def get_routing_profile(self, language: str = "cn") -> ModuleRoutingProfile:
        return ModuleRoutingProfile(
            module_id=self._module_id,
            display_name="Fake Ask",
            interaction_mode=InteractionMode.ASK_BEFORE_RUN,
            scope_summary="Propose durable updates after user confirmation.",
            when_to_trigger="Reusable method found.",
            when_to_skip="One-off fact.",
            action_instruction="Append a short question at end of reply.",
            priority=20,
        )

    def evaluate_trigger_signal(self, summary: TurnSignalSummary) -> ModuleTriggerSignal:
        del summary
        return ModuleTriggerSignal(
            module_id=self._module_id,
            should_trigger=self._should_signal,
            reason="ask_signal" if self._should_signal else "",
        )

    def has_proposed_in_reply(self, assistant_output: str) -> bool:
        return "是否发起演进" in assistant_output


def test_shared_trajectory_hub_dual_views_and_immutable_snapshot():
    hub = SharedTrajectoryHub(max_trajectory_spans=50)
    scope = ("agent", "sess-1", "agent-1")

    hub.on_before_invoke(scope, session_id="sess-1")
    hub.merge_increment(scope, _make_trajectory("0000000000000001", "bash"), {"session_id": "sess-1"})

    # Second invoke resets invoke_window while keeping session_window cumulative.
    hub.on_before_invoke(scope, session_id="sess-1")
    hub.merge_increment(scope, _make_trajectory("0000000000000002", "read_file", failed=True), {"session_id": "sess-1"})

    session_view = hub.get_view(scope, TrajectoryViewKind.SESSION_WINDOW)
    invoke_view = hub.get_view(scope, TrajectoryViewKind.INVOKE_LOCAL)
    assert session_view is not None
    assert invoke_view is not None
    session_spans = session_view.copy_compact_payload()["resourceSpans"][0]["scopeSpans"][0]["spans"]
    invoke_spans = invoke_view.copy_compact_payload()["resourceSpans"][0]["scopeSpans"][0]["spans"]
    assert len(session_spans) == 2
    assert len(invoke_spans) == 1

    snap = hub.freeze_snapshot(scope, session_id="sess-1", view_kind=TrajectoryViewKind.INVOKE_LOCAL)
    assert snap is not None
    assert snap.view_kind == TrajectoryViewKind.INVOKE_LOCAL
    assert isinstance(snap.messages, tuple)


def test_unified_trigger_gate_decision_d2_and_strategies():
    ask_mod = _FakeAskModule(should_signal=True)
    silent_mod = _FakeSilentEvolutionModule(should_signal=False)
    gate = UnifiedTriggerGate(SignalUnionTriggerGate(fallback_interval=5))

    def _summary(**overrides) -> TurnSignalSummary:
        base = dict(
            session_id="sess-1",
            scope_key=("agent", "sess-1", ""),
            turn_index=1,
            turns_since_last_check=1,
            is_follow_up=False,
            run_kind="",
            invoke_tool_calls=2,
            has_execution_failure=False,
            assistant_output="Done.",
        )
        base.update(overrides)
        return TurnSignalSummary(**base)

    # Blocked on follow-up and cron/heartbeat.
    assert not gate.evaluate(_summary(is_follow_up=True), [ask_mod]).should_trigger
    assert not gate.evaluate(_summary(run_kind="cron"), [ask_mod]).should_trigger
    assert not gate.evaluate(_summary(run_kind="heartbeat"), [ask_mod]).should_trigger

    # Silent dispatch by one module must NOT suppress an unrelated signaling sibling module.
    sibling_still_triggers = gate.evaluate(
        _summary(silent_dispatched_modules=frozenset({"fake_silent"})),
        [ask_mod, silent_mod],
    )
    assert sibling_still_triggers.should_trigger
    assert any("fake_ask:ask_signal" in r for r in sibling_still_triggers.reasons)

    # When remaining modules have no signal (or only silent_mod is enabled), silent dispatch skips fallback
    # and reports ONLY the silently handled module ID.
    quiet_ask = _FakeAskModule(should_signal=False)
    dispatched = gate.evaluate(
        _summary(silent_dispatched_modules=frozenset({"fake_silent"})),
        [quiet_ask, silent_mod],
    )
    assert not dispatched.should_trigger
    assert dispatched.skipped_reason == "already_silent_dispatched"
    assert dispatched.handled_module_ids == ("fake_silent",)

    proposed = gate.evaluate(_summary(assistant_output="已完成，是否发起演进？"), [ask_mod, silent_mod])
    assert not proposed.should_trigger
    assert proposed.skipped_reason == "already_proposed_in_reply"
    assert proposed.handled_module_ids == ("fake_ask",)

    # Triggers via OR union of module signals.
    triggered = gate.evaluate(_summary(), [ask_mod, silent_mod])
    assert triggered.should_trigger
    assert any("fake_ask:ask_signal" in r for r in triggered.reasons)

    # Fixed interval strategy can be swapped in cleanly.
    gate.strategy = FixedIntervalTriggerGate(interval=3)
    assert not gate.evaluate(_summary(turns_since_last_check=2), [_FakeAskModule(should_signal=False)]).should_trigger
    assert gate.evaluate(_summary(turns_since_last_check=3), [_FakeAskModule(should_signal=False)]).should_trigger


@pytest.mark.asyncio
async def test_silent_task_runner_suppression_isolation_and_per_module_aclose():
    processor = TrajectorySpanProcessor()
    runner = SilentTaskRunner(trajectory_span_processor=processor, global_max_concurrent=2)

    observed_suppressed: list[bool] = []
    mod_a_started = asyncio.Event()
    mod_a_release = asyncio.Event()
    mod_b_started = asyncio.Event()
    mod_b_finished = asyncio.Event()

    async def _task_a():
        observed_suppressed.append(is_llm_observation_suppressed())
        mod_a_started.set()
        await mod_a_release.wait()

    async def _task_b():
        mod_b_started.set()
        await asyncio.sleep(0.05)
        mod_b_finished.set()

    receipt_a = runner.submit("mod_a", _task_a, timeout=5.0)
    receipt_b = runner.submit("mod_b", _task_b, timeout=5.0)
    assert receipt_a.accepted and receipt_b.accepted

    await mod_a_started.wait()
    await mod_b_started.wait()
    assert observed_suppressed == [True]

    # Closing mod_a cancels only mod_a; mod_b finishes normally.
    await runner.aclose_module("mod_a", timeout=0.02, grace_timeout=0.5)
    assert runner.is_module_closing("mod_a")
    assert not runner.is_module_closing("mod_b")
    assert runner.submit("mod_a", _task_a).status == "rejected_closing"

    await asyncio.wait_for(mod_b_finished.wait(), timeout=2.0)
    await runner.aclose_all(timeout=1.0)


@pytest.mark.asyncio
async def test_manager_hot_register_unregister_reload_and_explicit_trigger():
    processor = TrajectorySpanProcessor()
    agent = _FakeAgent(language="cn")
    manager = EvolutionManager(trajectory_span_processor=processor, language="cn", auto_save=False)
    silent_mod = _FakeSilentEvolutionModule("ttse_mock", should_signal=False)
    ask_mod = _FakeAskModule("skill_mock", should_signal=False)

    await configure_unified_evolution_runtime(agent, manager=manager, modules=[ask_mod])
    assert agent.find_rails_by_type((UnifiedEvolutionRail,))
    assert agent.find_rails_by_type((EvolutionInterruptRail,))

    # Hot-register a SILENT_EXECUTE module at runtime.
    manager.register_module(silent_mod)
    assert "consult_ttse_mock" in agent.ability_manager.names()
    assert "dispatch_ttse_mock" in agent.ability_manager.names()
    assert agent.ability_manager.get("consult_ttse_mock").exposure is ToolExposure.DIRECT
    assert manager.silent_tool_names == {"dispatch_ttse_mock"}
    assert [s.agent_card.name for s in agent.deep_config.subagents] == ["ttse_mock_evolver"]

    # Simulate DeepAgent hot reload wiping subagents -> sync_after_reload restores them.
    agent.deep_config.subagents = []
    manager.sync_after_reload(agent)
    assert [s.agent_card.name for s in agent.deep_config.subagents] == ["ttse_mock_evolver"]

    # Explicit trigger forwards execution_mode cleanly (Decision D1).
    res = await manager.trigger_explicit(
        "ttse_mock",
        ExplicitTriggerRequest(action="induce", session_id="s1", execution_mode="pipeline"),
    )
    assert res.accepted is True
    assert res.data["execution_mode"] == "pipeline"

    # Model / language updates propagate.
    manager.update_llm(MagicMock(), "gpt-new")
    assert silent_mod.model_updates == ["gpt-new"]
    manager.update_language("en")
    assert silent_mod.language == "en"
    assert manager.interrupt_rail.language == "en"

    # Replay protection for auto_save (Anchor 5).
    agent.is_invoke_active = True
    effective = manager.set_auto_save(True, agent=agent, defer_if_pending=True)
    assert effective is False
    assert manager.auto_save_deferred is True
    agent.is_invoke_active = False
    effective = manager.set_auto_save(True, agent=agent, defer_if_pending=True)
    assert effective is True
    assert manager.auto_save_deferred is False

    # Hot-unregister removes tools, subagents, silent set, and calls module.aclose().
    removed = await manager.unregister_module("ttse_mock")
    assert removed is True
    assert silent_mod.closed is True
    assert "dispatch_ttse_mock" not in agent.ability_manager.names()
    assert manager.silent_tool_names == set()
    assert agent.deep_config.subagents == []

    # Unconfigure strips unified + interrupt rails cleanly.
    stripped = unconfigure_unified_evolution(agent)
    assert stripped == 2
    await manager.aclose()


@pytest.mark.asyncio
async def test_dynamic_evolution_interrupt_spec_registration():
    rail = EvolutionInterruptRail(auto_save=False, language="cn", specs=())
    assert rail.get_tools() == set()

    preflight_mock = AsyncMock(return_value={"count": 2})
    spec = EvolutionInterruptSpec(
        owner_module_id="custom_mod",
        tool_name="custom_mutate_tool",
        preflight=preflight_mock,
        render_approval_message=lambda args, res, lang: f"Approve {res['count']} change(s) ({lang})?",
        auto_confirm_key_fn=lambda args: f"custom:{args.get('target', 'default')}",
    )
    rail.register_spec(spec)
    assert "custom_mutate_tool" in rail.get_tools()

    inputs = ToolCallInputs(
        tool_name="custom_mutate_tool",
        tool_args={"target": "bank"},
        tool_call=ToolCall(id="call_custom", type="function", name="custom_mutate_tool", arguments="{}"),
    )
    ctx = AgentCallbackContext(agent=object(), session=None, inputs=inputs)

    with pytest.raises(AbortError) as exc_info:
        await rail.before_tool_call(ctx)
    assert isinstance(exc_info.value.cause, ToolInterruptException)
    assert "Approve 2 change(s) (cn)?" in exc_info.value.cause.request.message

    # Unregistering by owner removes tool interception.
    assert rail.unregister_owner("custom_mod") == 1
    assert "custom_mutate_tool" not in rail.get_tools()
    await rail.before_tool_call(ctx)  # No-op once unregistered.


@pytest.mark.asyncio
async def test_unified_rail_prompt_injection_and_single_fallback_followup():
    processor = TrajectorySpanProcessor()
    agent = _FakeAgent(language="cn")
    manager = EvolutionManager(
        trajectory_span_processor=processor,
        language="cn",
        trigger_strategy=SignalUnionTriggerGate(fallback_interval=5),
    )
    ask_mod = _FakeAskModule("ask_m", should_signal=True)
    silent_mod = _FakeSilentEvolutionModule("silent_m", should_signal=True)
    await configure_unified_evolution_runtime(agent, manager=manager, modules=[ask_mod, silent_mod])

    unified_rail = agent.find_rails_by_type((UnifiedEvolutionRail,))[0]
    session = SimpleNamespace(get_session_id=lambda: "sess-prompt", get_agent_id=lambda: "agent-1")

    ctx_model = AgentCallbackContext(agent=agent, session=session, inputs=SimpleNamespace())
    await unified_rail.before_model_call(ctx_model)
    section = agent.system_prompt_builder.get_section(SectionName.UNIFIED_EVOLUTION_ROUTING)
    assert section is not None
    rendered = section.render("cn")
    assert "[ask_m]" in rendered
    assert "[silent_m]" in rendered
    assert "SILENT_EXECUTE" in rendered
    assert "ASK_BEFORE_RUN" in rendered

    # Even when both modules signal, at most ONE merged fallback follow-up is enqueued.
    ctx_invoke = AgentCallbackContext(
        agent=agent,
        session=session,
        inputs=InvokeInputs(conversation_id="sess-prompt", query="do work"),
    )
    await unified_rail.before_invoke(ctx_invoke)
    ctx_iter = AgentCallbackContext(
        agent=agent,
        session=session,
        inputs=SimpleNamespace(result={"output": "任务完成。"}, is_follow_up=False, run_kind=""),
    )
    await unified_rail._on_after_task_iteration(ctx_iter, trajectory=None)
    assert len(agent._loop_controller.follow_ups) == 1
    follow_up = agent._loop_controller.follow_ups[0]
    assert f"<{UNIFIED_EVOLUTION_FOLLOW_UP_TAG}>" in follow_up
    assert NO_USER_OUTPUT_SENTINEL in follow_up
    assert silent_mod.maintenance_ticks == [1]

    await unified_rail.after_invoke(ctx_invoke)
    await manager.aclose()


@pytest.mark.asyncio
async def test_history_attachment_injection_stale_clear_and_unregister_cleanup():
    processor = TrajectorySpanProcessor()
    agent = _FakeAgent(language="cn")
    added: list[tuple[str, str, str]] = []
    cleared: list[tuple[str, str]] = []

    class _FakeAttachmentManager:
        async def add_section(self, *, session_id: str, section: str, content: str, **kwargs) -> None:
            del kwargs
            added.append((session_id, section, content))

        async def clear_section(self, *, session_id: str, section: str) -> None:
            cleared.append((session_id, section))

    agent.prompt_attachment_manager = _FakeAttachmentManager()

    class _AttachmentModule(_FakeSilentEvolutionModule):
        def __init__(self) -> None:
            super().__init__("attach_mod")
            self.catalog_text = "# FACT\n1. Use uv."

        def get_history_attachments(self, ctx, language: str = "cn"):
            del ctx, language
            if not self.catalog_text:
                return ()
            return (
                HistoryAttachmentContribution(
                    attachment_id="ttse_catalog",
                    content=self.catalog_text,
                    priority=200,
                ),
            )

    manager = EvolutionManager(trajectory_span_processor=processor, language="cn")
    mod = _AttachmentModule()
    await configure_unified_evolution_runtime(agent, manager=manager, modules=[mod])
    unified_rail = agent.find_rails_by_type((UnifiedEvolutionRail,))[0]
    session = SimpleNamespace(get_session_id=lambda: "sess-att")
    ctx = AgentCallbackContext(agent=agent, session=session, inputs=SimpleNamespace())

    # First call injects attachment.
    await unified_rail.before_model_call(ctx)
    assert added == [("sess-att", "ttse_catalog", "# FACT\n1. Use uv.")]
    assert cleared == []

    # When module stops emitting the section, stale attachment is cleared automatically.
    mod.catalog_text = ""
    await unified_rail.before_model_call(ctx)
    assert cleared == [("sess-att", "ttse_catalog")]

    # Re-emit and verify unregister_module clears tracked attachments.
    mod.catalog_text = "# TIP\n1. Verify first."
    await unified_rail.before_model_call(ctx)
    await manager.unregister_module("attach_mod")
    assert cleared == [("sess-att", "ttse_catalog"), ("sess-att", "ttse_catalog")]
    await manager.aclose()


def test_shared_trajectory_hub_passes_invoke_local_flag(monkeypatch):
    from openjiuwen.harness.rails.evolution.manager import trajectory_hub as hub_mod

    seen_flags: list[bool] = []

    def _spy_project(trajectory, *, fields, invoke_local=False):
        del trajectory, fields
        seen_flags.append(bool(invoke_local))
        return [{"role": "user", "content": "hi"}]

    monkeypatch.setattr(hub_mod, "trajectory_to_messages", _spy_project)
    hub = SharedTrajectoryHub()
    scope = ("agent", "sess-local", "agent-1")
    hub.on_before_invoke(scope, session_id="sess-local")
    hub.merge_increment(scope, _make_trajectory("0000000000000003", "bash"), {"session_id": "sess-local"})

    hub.freeze_snapshot(scope, session_id="sess-local", view_kind=TrajectoryViewKind.INVOKE_LOCAL)
    hub.freeze_snapshot(scope, session_id="sess-local", view_kind=TrajectoryViewKind.SESSION_WINDOW)
    assert seen_flags == [True, False]


@pytest.mark.asyncio
async def test_unified_rail_after_invoke_fallback_when_task_loop_disabled():
    processor = TrajectorySpanProcessor()
    agent = _FakeAgent(language="cn")
    manager = EvolutionManager(trajectory_span_processor=processor, language="cn")
    mod = _FakeSilentEvolutionModule("no_loop_mod")
    await configure_unified_evolution_runtime(agent, manager=manager, modules=[mod])
    unified_rail = agent.find_rails_by_type((UnifiedEvolutionRail,))[0]
    session = SimpleNamespace(get_session_id=lambda: "sess-noloop", get_agent_id=lambda: "agent-1")

    ctx_invoke = AgentCallbackContext(
        agent=agent,
        session=session,
        inputs=InvokeInputs(conversation_id="sess-noloop", query="hello"),
    )
    await unified_rail.before_invoke(ctx_invoke)
    # Skip _on_after_task_iteration to simulate enable_task_loop=False.
    await unified_rail.after_invoke(ctx_invoke)
    assert mod.maintenance_ticks == [1]
    await manager.aclose()


@pytest.mark.asyncio
async def test_unified_rail_routing_priority_no_conflict_skips_tool_call_wrapper_and_uses_builder_language():
    from openjiuwen.core.single_agent.rail.base import ToolCallInputs
    from openjiuwen.harness.rails.evolution.manager.modules.skill_evolution import SkillEvolutionModule

    processor = TrajectorySpanProcessor()
    agent = _FakeAgent(language="en")
    enqueued_prompts: list[str] = []
    agent._loop_controller = SimpleNamespace(enqueue_follow_up=enqueued_prompts.append)

    manager = EvolutionManager(trajectory_span_processor=processor, language="cn")
    ask_mod = _FakeAskModule("ask_lang", should_signal=True)
    await configure_unified_evolution_runtime(agent, manager=manager, modules=[ask_mod])
    unified_rail = agent.find_rails_by_type((UnifiedEvolutionRail,))[0]
    session = SimpleNamespace(get_session_id=lambda: "sess-lang", get_agent_id=lambda: "agent-1")

    # 1) Routing section uses priority=95 (registered cleanly without collisions).
    await unified_rail.before_model_call(AgentCallbackContext(agent=agent, session=session, inputs=SimpleNamespace()))
    section = agent.system_prompt_builder.get_section(SectionName.UNIFIED_EVOLUTION_ROUTING)
    assert section is not None
    assert section.priority == 95

    # 2) ProgressiveToolRail outer `tool_call` wrapper is skipped to avoid double counting.
    await unified_rail.before_invoke(
        AgentCallbackContext(agent=agent, session=session, inputs=InvokeInputs(conversation_id="sess-lang", query="hi"))
    )
    await unified_rail._on_after_tool_call(
        AgentCallbackContext(
            agent=agent,
            session=session,
            inputs=ToolCallInputs(
                tool_name="tool_call",
                tool_args={"name": "bash", "args": {"command": "echo hi"}},
                tool_result={"ok": True},
            ),
        ),
        None,
    )
    await unified_rail._on_after_tool_call(
        AgentCallbackContext(
            agent=agent,
            session=session,
            inputs=ToolCallInputs(tool_name="bash", tool_args={"command": "echo hi"}, tool_result={"ok": True}),
        ),
        None,
    )
    assert manager.trajectory_hub._invoke_tool_calls["sess-lang"] == 1

    # 3) Interrupted turn (waiting for approval) must NOT enqueue a fallback follow-up.
    await unified_rail._on_after_task_iteration(
        AgentCallbackContext(
            agent=agent,
            session=session,
            inputs=SimpleNamespace(result={"result_type": "interrupt"}),
        ),
        None,
    )
    assert enqueued_prompts == []

    # 4) Fallback follow-up dynamically follows builder.language ("en") even when manager.language is "cn".
    await unified_rail._on_after_task_iteration(
        AgentCallbackContext(agent=agent, session=session, inputs=SimpleNamespace(result={"output": "Done."})),
        None,
    )
    assert len(enqueued_prompts) == 1
    assert "fallback evolution self-check" in enqueued_prompts[0]

    # 5) Natural Chinese evolution phrasing is detected as an in-turn proposal.
    dummy_mod = SkillEvolutionModule.__new__(SkillEvolutionModule)
    assert dummy_mod.has_proposed_in_reply("是否要把这条规则写入该技能的长期格式约束？") is True
    assert dummy_mod.has_proposed_in_reply("Would you like me to save to the skill?") is True
    await manager.aclose()


@pytest.mark.asyncio
async def test_fake_silent_module_full_lifecycle_end_to_end():
    """End-to-end contract test wiring a SILENT_EXECUTE test double through every EvolutionManager seam:
    hot-register -> routing prompt + history attachment -> real silent dispatch tool invoke
    -> INVOKE_LOCAL snapshot freeze + SilentTaskRunner background execution + observation suppression
    -> trigger-gate suppression of redundant fallback -> maintenance tick -> trigger_explicit (pipeline/agent)
    -> hot-unregister draining only its own in-flight task while keeping sibling modules intact.
    """
    processor = TrajectorySpanProcessor()
    agent = _FakeAgent(language="cn")
    added_attachments: list[tuple[str, str, str]] = []
    cleared_attachments: list[tuple[str, str]] = []

    class _FakeAttachmentMgr:
        async def add_section(self, *, session_id: str, section: str, content: str, **kwargs) -> None:
            del kwargs
            added_attachments.append((session_id, section, content))

        async def clear_section(self, *, session_id: str, section: str) -> None:
            cleared_attachments.append((session_id, section))

    agent.prompt_attachment_manager = _FakeAttachmentMgr()

    bg_started = asyncio.Event()
    bg_release = asyncio.Event()
    bg_finished = asyncio.Event()
    bg_observations: list[dict[str, Any]] = []

    class _DispatchTool:
        def __init__(self, module_id: str, manager: EvolutionManager) -> None:
            self.card = ToolCard(id=f"tool_dispatch_{module_id}", name=f"dispatch_{module_id}", description="silent")
            self._module_id = module_id
            self._manager = manager

        async def invoke(self, inputs: dict[str, Any]) -> dict[str, Any]:
            session_id = str(inputs["session_id"])
            capture = self._manager.get_active_capture(session_id=session_id)
            assert capture is not None
            frozen = self._manager.freeze_snapshot(
                scope_key=capture.scope_key,
                session_id=session_id,
                view_kind=TrajectoryViewKind.INVOKE_LOCAL,
                extra={"reason": inputs.get("reason", "")},
            )
            assert frozen is not None

            async def _background_job() -> None:
                bg_observations.append(
                    {
                        "suppressed": is_llm_observation_suppressed(),
                        "view_kind": frozen.view_kind,
                        "session_id": frozen.session_id,
                        "extra": dict(frozen.extra),
                        "has_trajectory": frozen.trajectory is not None,
                    }
                )
                bg_started.set()
                await bg_release.wait()
                bg_finished.set()

            receipt = self._manager.dispatch_silent(
                self._module_id,
                _background_job,
                session_id=session_id,
                timeout=5.0,
                suppress_observation=True,
                task_label="induce",
            )
            assert receipt.accepted is True
            self._manager.mark_silent_dispatched(session_id, self._module_id)
            return {"status": receipt.status, "task_id": receipt.task_id}

    class _LiveFakeSilentModule(_FakeSilentEvolutionModule):
        def get_tools(self, context: ModuleBindingContext):
            return (
                ToolRegistration(
                    tool=_FakeTool(f"consult_{self._module_id}"),
                    direct_exposure=True,
                    internal_silent=False,
                ),
                ToolRegistration(
                    tool=_DispatchTool(self._module_id, context.manager),
                    direct_exposure=True,
                    internal_silent=True,
                ),
            )

        def get_history_attachments(self, ctx, language: str = "cn"):
            del ctx, language
            return (
                HistoryAttachmentContribution(
                    attachment_id="fake_ttse_catalog",
                    content="# FACT\n1. Always verify seams.",
                    priority=200,
                ),
            )

    manager = EvolutionManager(
        trajectory_span_processor=processor,
        language="cn",
        trigger_strategy=SignalUnionTriggerGate(fallback_interval=5),
    )
    ask_mod = _FakeAskModule("ask_sibling", should_signal=False)
    await configure_unified_evolution_runtime(agent, manager=manager, modules=[ask_mod])
    unified_rail = agent.find_rails_by_type((UnifiedEvolutionRail,))[0]

    # 1) Hot-register silent module at runtime.
    silent_mod = _LiveFakeSilentModule("ttse_fake", should_signal=True)
    manager.register_module(silent_mod)
    assert manager.silent_tool_names == {"dispatch_ttse_fake"}
    assert "consult_ttse_fake" in agent.ability_manager.names()
    assert agent.ability_manager.get("consult_ttse_fake").exposure is ToolExposure.DIRECT
    assert [s.agent_card.name for s in agent.deep_config.subagents] == ["ttse_fake_evolver"]

    # 2) before_model_call injects unified routing section + history attachment.
    session = SimpleNamespace(get_session_id=lambda: "sess-e2e-silent", get_agent_id=lambda: "agent-1")
    await unified_rail.before_model_call(AgentCallbackContext(agent=agent, session=session, inputs=SimpleNamespace()))
    routing = agent.system_prompt_builder.get_section(SectionName.UNIFIED_EVOLUTION_ROUTING)
    assert routing is not None
    assert "[ttse_fake]" in routing.render("cn")
    assert "[ask_sibling]" in routing.render("cn")
    assert added_attachments == [("sess-e2e-silent", "fake_ttse_catalog", "# FACT\n1. Always verify seams.")]

    # 3) Real turn: invoke capture -> trajectory increment -> invoke dispatch tool -> instant return while bg runs.
    ctx_invoke = AgentCallbackContext(
        agent=agent,
        session=session,
        inputs=InvokeInputs(conversation_id="sess-e2e-silent", query="fix deployment script"),
    )
    await unified_rail.before_invoke(ctx_invoke)
    capture = manager.get_active_capture(session_id="sess-e2e-silent")
    assert capture is not None
    unified_rail._merge_clean_increment(capture, _make_trajectory("00000000000000a1", "bash"))

    dispatch_tool = agent.ability_manager._items["dispatch_ttse_fake"][1]
    tool_res = await dispatch_tool.invoke({"session_id": "sess-e2e-silent", "reason": "reusable fix"})
    assert tool_res["status"] == "accepted"
    assert not bg_finished.is_set()  # Non-blocking return while background job is still executing.
    await asyncio.wait_for(bg_started.wait(), timeout=2.0)

    # Background job ran with observation suppression active and an INVOKE_LOCAL snapshot.
    assert len(bg_observations) == 1
    assert bg_observations[0]["suppressed"] is True
    assert bg_observations[0]["view_kind"] is TrajectoryViewKind.INVOKE_LOCAL
    assert bg_observations[0]["has_trajectory"] is True
    assert bg_observations[0]["extra"] == {"reason": "reusable fix"}

    # 4) After task iteration: silent dispatch suppresses fallback follow-up, while maintenance tick still fires.
    await unified_rail._on_after_task_iteration(
        AgentCallbackContext(agent=agent, session=session, inputs=SimpleNamespace(result={"output": "Done."})),
        trajectory=None,
    )
    assert agent._loop_controller.follow_ups == []
    assert silent_mod.maintenance_ticks == [1]

    bg_release.set()
    await asyncio.wait_for(bg_finished.wait(), timeout=2.0)
    await unified_rail.after_invoke(ctx_invoke)

    # 5) Explicit trigger supports both pipeline and agent execution modes.
    res_pipe = await manager.trigger_explicit(
        "ttse_fake",
        ExplicitTriggerRequest(action="induce", session_id="sess-e2e-silent", execution_mode="pipeline"),
    )
    res_agent = await manager.trigger_explicit(
        "ttse_fake",
        ExplicitTriggerRequest(action="induce", session_id="sess-e2e-silent", execution_mode="agent"),
    )
    assert res_pipe.accepted and res_pipe.data["execution_mode"] == "pipeline"
    assert res_agent.accepted and res_agent.data["execution_mode"] == "agent"

    # 6) Hot-unregister drains/cancels an in-flight silent task, clears attachment/tools/subagents, keeps sibling intact.
    hang_started = asyncio.Event()
    hang_cancelled = False

    async def _hanging_bg() -> None:
        nonlocal hang_cancelled
        hang_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            hang_cancelled = True
            raise

    manager.dispatch_silent("ttse_fake", _hanging_bg, session_id="sess-e2e-silent", timeout=10.0)
    await asyncio.wait_for(hang_started.wait(), timeout=2.0)

    removed = await manager.unregister_module("ttse_fake", drain_timeout=0.02, grace_timeout=0.5)
    assert removed is True
    assert hang_cancelled is True
    assert silent_mod.closed is True
    assert manager.silent_tool_names == set()
    assert "dispatch_ttse_fake" not in agent.ability_manager.names()
    assert "consult_ttse_fake" not in agent.ability_manager.names()
    assert agent.deep_config.subagents == []
    assert ("sess-e2e-silent", "fake_ttse_catalog") in cleared_attachments
    assert manager.get_module("ask_sibling") is ask_mod

    await manager.aclose()


@pytest.mark.asyncio
async def test_silent_task_runner_semaphore_order_prevents_global_starvation():
    """P1-3 regression: queued tasks in one module must not occupy global slots and starve other modules."""
    runner = SilentTaskRunner(global_max_concurrent=2, default_timeout=5.0)
    runner.configure_module_limit("ttse", 1)
    runner.configure_module_limit("skill_evolution", 1)

    ttse_1_started = asyncio.Event()
    release_ttse_1 = asyncio.Event()
    skill_done = asyncio.Event()

    async def _ttse_task_1() -> None:
        ttse_1_started.set()
        await release_ttse_1.wait()

    async def _ttse_task_2() -> None:
        await asyncio.sleep(0.01)

    async def _skill_task() -> None:
        skill_done.set()

    runner.submit("ttse", _ttse_task_1, task_label="t1")
    await asyncio.wait_for(ttse_1_started.wait(), timeout=2.0)
    runner.submit("ttse", _ttse_task_2, task_label="t2")
    await asyncio.sleep(0.02)

    # With module_sem acquired before global_sem, ttse_task_2 waits on module_sem and leaves global slot #2 free.
    runner.submit("skill_evolution", _skill_task, task_label="score")
    await asyncio.wait_for(skill_done.wait(), timeout=1.0)

    release_ttse_1.set()
    await runner.aclose_all(timeout=2.0, grace_timeout=1.0)


@pytest.mark.asyncio
async def test_silent_task_runner_aclose_raises_and_retains_stubborn_task_handles():
    """P1-5 regression: stubborn uncancellable tasks raise TimeoutError and retain handles."""
    runner = SilentTaskRunner(global_max_concurrent=1, default_timeout=10.0)
    started = asyncio.Event()
    allow_exit = asyncio.Event()

    async def _stubborn_task() -> None:
        started.set()
        while not allow_exit.is_set():
            try:
                await allow_exit.wait()
            except asyncio.CancelledError:
                continue

    runner.submit("ttse", _stubborn_task, task_label="stubborn")
    await asyncio.wait_for(started.wait(), timeout=2.0)

    with pytest.raises(TimeoutError):
        await runner.aclose_module("ttse", timeout=0.02, grace_timeout=0.05)

    assert runner.active_task_count("ttse") == 1
    allow_exit.set()
    await runner.aclose_module("ttse", timeout=2.0, grace_timeout=1.0)
    assert runner.active_task_count("ttse") == 0


@pytest.mark.asyncio
async def test_shared_trajectory_hub_lru_eviction_and_no_parent_scope_duplication():
    """P1-2 regression: hub evicts oldest sessions beyond max_sessions and rail does not duplicate parent _scope_windows."""
    hub = SharedTrajectoryHub(max_trajectory_spans=50, max_sessions=2)
    for sid in ("s1", "s2", "s3"):
        scope = ("agent", sid, "")
        hub.on_before_invoke(scope, session_id=sid)
        hub.merge_increment(scope, _make_trajectory(f"000000000000000{sid[-1]}"), {"session_id": sid})

    assert hub.get_view(("agent", "s1", ""), TrajectoryViewKind.SESSION_WINDOW) is None
    assert hub.get_view(("agent", "s2", ""), TrajectoryViewKind.SESSION_WINDOW) is not None
    assert hub.get_view(("agent", "s3", ""), TrajectoryViewKind.SESSION_WINDOW) is not None

    hub.evict_session("s2")
    assert hub.get_view(("agent", "s2", ""), TrajectoryViewKind.SESSION_WINDOW) is None

    # UnifiedEvolutionRail._merge_clean_increment writes only to SharedTrajectoryHub (not parent _scope_windows).
    processor = TrajectorySpanProcessor()
    manager = EvolutionManager(trajectory_span_processor=processor, language="cn")
    rail = UnifiedEvolutionRail(manager)
    capture = SimpleNamespace(
        scope_key=("agent", "sess-dedup", "agent-1"),
        session_id="sess-dedup",
        member_id="agent-1",
        team_id=None,
    )
    rail._merge_clean_increment(capture, _make_trajectory("0" * 15 + "9"))
    assert rail._scope_windows == {}
    assert rail.get_trajectory(session_id="sess-dedup", member_id="agent-1") is not None
    await manager.aclose()


def test_registry_unregister_checks_card_identity_and_clears_detached_attachments():
    """P1-2 & P1-6 regression: card identity guard on tool removal + detached attachment cleanup."""
    from openjiuwen.harness.rails.evolution.manager.registry import EvolutionRegistry

    class _CardAbilityMgr:
        def __init__(self) -> None:
            self.cards: dict[str, Any] = {}

        def add_ability(self, card, tool) -> None:
            del tool
            self.cards[card.name] = card

        def get(self, name: str):
            return self.cards.get(name)

        def remove_ability(self, name: str) -> None:
            self.cards.pop(name, None)

    agent = SimpleNamespace(ability_manager=_CardAbilityMgr(), deep_config=SimpleNamespace(subagents=[]))
    reg = EvolutionRegistry()
    own_tool = _FakeTool("shared_tool")
    foreign_card = ToolCard(id="foreign_id", name="shared_tool", description="foreign")
    registrations = [ToolRegistration(tool=own_tool)]

    reg._register_runtime_tools(agent, registrations)
    assert agent.ability_manager.get("shared_tool") is own_tool.card

    # Replace with foreign card of same name -> _unregister_runtime_tools must NOT remove foreign card.
    agent.ability_manager.cards["shared_tool"] = foreign_card
    reg._unregister_runtime_tools(agent, registrations)
    assert agent.ability_manager.get("shared_tool") is foreign_card

    # Restore own card -> now _unregister_runtime_tools removes it.
    agent.ability_manager.cards["shared_tool"] = own_tool.card
    reg._unregister_runtime_tools(agent, registrations)
    assert agent.ability_manager.get("shared_tool") is None

    # Unregistering when agent=None also clears _history_attachments_by_module.
    class _TinyMod(EvolutionModule):
        module_id = "tiny"
        interaction_mode = InteractionMode.ASK_BEFORE_RUN
        required_trajectory_view = TrajectoryViewKind.SESSION_WINDOW

        def get_routing_profile(self, language: str = "cn"):
            del language
            return None

    mod = _TinyMod()
    reg.register(mod, manager=None, agent=None)
    reg.record_module_history_attachment("tiny", "sess-x", "sec-x")
    reg.unregister("tiny", manager=None, agent=None)
    assert reg.get_module_history_attachments("tiny") == set()


def test_signal_union_gate_defaults_and_strict_tool_failure_detection():
    """Option A regression: default trigger_on_execution_failure=False + strict failure detection."""
    default_strategy = SignalUnionTriggerGate(fallback_interval=5)
    assert default_strategy.trigger_on_execution_failure is False

    quiet_mod = _FakeAskModule(should_signal=False)
    gate = UnifiedTriggerGate(default_strategy)
    fail_summary = TurnSignalSummary(
        session_id="sess-opt-a",
        scope_key=("agent", "sess-opt-a", ""),
        turn_index=1,
        turns_since_last_check=1,
        is_follow_up=False,
        run_kind="",
        invoke_tool_calls=2,
        has_execution_failure=True,
        assistant_output="Done.",
    )
    # Default Option A does NOT fire global fallback purely on execution failure.
    assert not gate.evaluate(fail_summary, [quiet_mod]).should_trigger

    # Explicit opt-in still triggers when configured.
    opt_in_gate = UnifiedTriggerGate(
        SignalUnionTriggerGate(fallback_interval=5, trigger_on_execution_failure=True)
    )
    opt_in_decision = opt_in_gate.evaluate(fail_summary, [quiet_mod])
    assert opt_in_decision.should_trigger
    assert "execution_failure" in opt_in_decision.reasons

    # Strict _is_tool_span_failure: read_file/grep output text with traceback or exit code is NOT a failure.
    def _otlp_tool_traj(span_id: str, tool_name: str, result_text: str, *, status_code: int | None = None) -> Trajectory:
        span: dict[str, Any] = {
            "traceId": "0" * 31 + "1",
            "spanId": span_id,
            "name": f"tool.{tool_name}",
            "startTimeUnixNano": "1000",
            "endTimeUnixNano": "2000",
            "attributes": [
                {"key": "gen_ai.operation.name", "value": {"stringValue": "execute_tool"}},
                {"key": "gen_ai.tool.name", "value": {"stringValue": tool_name}},
                {"key": "gen_ai.tool.call.result", "value": {"stringValue": result_text}},
            ],
        }
        if status_code is not None:
            span["status"] = {"code": status_code}
        return Trajectory.from_otlp(
            {
                "resourceSpans": [
                    {
                        "resource": {
                            "attributes": [
                                {"key": TRAJECTORY_ID, "value": {"stringValue": f"traj-{span_id}"}},
                            ]
                        },
                        "scopeSpans": [{"spans": [span]}],
                    }
                ]
            }
        )

    hub = SharedTrajectoryHub()
    scope_key = ("agent", "sess-strict", "")
    dummy_ctx = AgentCallbackContext(agent=None, session=None, inputs=SimpleNamespace(result={"output": "Done."}))

    hub.on_before_invoke(scope_key, session_id="sess-strict")
    hub.merge_increment(
        scope_key,
        _otlp_tool_traj("1" * 16, "read_file", "Traceback (most recent call last):\nCommand exited with code 1\n"),
        {},
    )
    hub.merge_increment(
        scope_key,
        _otlp_tool_traj("2" * 16, "grep", "Command exited with code 1"),
        {},
    )
    summary_read = hub.extract_turn_summary(dummy_ctx, scope_key=scope_key, session_id="sess-strict")
    assert summary_read.has_execution_failure is False

    # Shell tool with non-zero exit code IS a real failure.
    hub.merge_increment(
        scope_key,
        _otlp_tool_traj("3" * 16, "bash", "pytest failed\nCommand exited with code 1"),
        {},
    )
    summary_bash = hub.extract_turn_summary(dummy_ctx, scope_key=scope_key, session_id="sess-strict")
    assert summary_bash.has_execution_failure is True

    # OTLP error status code (2) on any tool is also detected as a real failure.
    hub.on_before_invoke(scope_key, session_id="sess-strict")
    hub.merge_increment(
        scope_key,
        _otlp_tool_traj("4" * 16, "read_file", "permission denied", status_code=2),
        {},
    )
    summary_otlp = hub.extract_turn_summary(dummy_ctx, scope_key=scope_key, session_id="sess-strict")
    assert summary_otlp.has_execution_failure is True


@pytest.mark.asyncio
async def test_per_module_notify_check_completed_preserves_sibling_counters_and_global_watermark():
    """Partial notify_check_completed only resets handled modules and preserves global check watermark."""
    class _CountingMod(_FakeAskModule):
        def __init__(self, module_id: str) -> None:
            super().__init__(module_id=module_id, should_signal=False)
            self.check_resets: list[tuple[str, bool]] = []

        def on_check_completed(self, session_id: str, *, triggered_fallback: bool = False) -> None:
            self.check_resets.append((session_id, triggered_fallback))

    mod_a = _CountingMod("mod_a")
    mod_b = _CountingMod("mod_b")
    manager = EvolutionManager(trajectory_span_processor=TrajectorySpanProcessor(), language="cn")
    manager.register_module(mod_a)
    manager.register_module(mod_b)

    scope_key = ("agent", "sess-iso", "")
    user_ctx = AgentCallbackContext(agent=None, session=None, inputs=SimpleNamespace(result={"output": "Done."}))
    follow_up_ctx = AgentCallbackContext(
        agent=None,
        session=None,
        inputs=SimpleNamespace(is_follow_up=True, result={"output": "Done."}),
    )
    for _ in range(3):
        manager.trajectory_hub.extract_turn_summary(user_ctx, scope_key=scope_key, session_id="sess-iso")

    # Partial check completion for mod_a ONLY.
    manager.notify_check_completed("sess-iso", turn_index=3, triggered_fallback=False, module_ids=("mod_a",))
    assert mod_a.check_resets == [("sess-iso", False)]
    assert mod_b.check_resets == []
    # Global turns_since_last_check stays at 3 (not wiped by single-module handling).
    assert (
        manager.trajectory_hub.extract_turn_summary(
            follow_up_ctx, scope_key=scope_key, session_id="sess-iso"
        ).turns_since_last_check
        == 3
    )

    # Full check completion (merged fallback or all modules covered) resets everyone and advances watermark.
    manager.notify_check_completed("sess-iso", turn_index=3, triggered_fallback=True, module_ids=None)
    assert len(mod_a.check_resets) == 2
    assert mod_b.check_resets == [("sess-iso", True)]
    assert (
        manager.trajectory_hub.extract_turn_summary(
            follow_up_ctx, scope_key=scope_key, session_id="sess-iso"
        ).turns_since_last_check
        == 0
    )
    await manager.aclose()


@pytest.mark.asyncio
async def test_follow_up_round_boundary_source_queue_and_deep_agent_emission():
    """In-band follow_up_round_boundary contract: queue source tagging + DeepAgent marker emission."""
    from openjiuwen.harness.deep_agent import DeepAgent
    from openjiuwen.harness.rails.evolution import (
        FOLLOW_UP_ROUND_BOUNDARY_EVENT,
        FOLLOW_UP_SOURCE_EVOLUTION_SELF_CHECK,
    )
    from openjiuwen.harness.task_loop.loop_queues import LoopQueues

    # 1) LoopQueues tracks FIFO source tags without breaking drain_follow_up() -> List[str].
    queues = LoopQueues()
    queues.push_follow_up("msg-a", source=FOLLOW_UP_SOURCE_EVOLUTION_SELF_CHECK)
    queues.push_follow_up("msg-b")
    assert queues.drain_follow_up() == ["msg-a", "msg-b"]
    assert queues.consume_follow_up_source("msg-a") == FOLLOW_UP_SOURCE_EVOLUTION_SELF_CHECK
    assert queues.consume_follow_up_source("msg-a") is None
    assert queues.consume_follow_up_source("msg-b") is None

    # 2) UnifiedEvolutionRail passes source=FOLLOW_UP_SOURCE_EVOLUTION_SELF_CHECK when enqueueing fallback.
    recorded_enqueues: list[tuple[str, str | None]] = []

    class _SourceAwareController:
        def enqueue_follow_up(self, msg: str, *, source: str | None = None) -> None:
            recorded_enqueues.append((msg, source))

        def consume_follow_up_source(self, msg: str) -> str | None:
            for m, src in recorded_enqueues:
                if m == msg:
                    return src
            return None

    controller = _SourceAwareController()
    agent = _FakeAgent(language="cn")
    agent._loop_controller = controller
    manager = EvolutionManager(trajectory_span_processor=TrajectorySpanProcessor(), language="cn")
    ask_mod = _FakeAskModule("ask_src", should_signal=True)
    await configure_unified_evolution_runtime(agent, manager=manager, modules=[ask_mod])
    unified_rail = agent.find_rails_by_type((UnifiedEvolutionRail,))[0]

    session = SimpleNamespace(get_session_id=lambda: "sess-src")
    enqueued = unified_rail._enqueue_unified_fallback_follow_up(
        AgentCallbackContext(agent=agent, session=session, inputs=SimpleNamespace()),
        session_id="sess-src",
        reasons=("ask_src:signal",),
    )
    assert enqueued is True
    assert len(recorded_enqueues) == 1
    enqueued_prompt, enqueued_source = recorded_enqueues[0]
    assert enqueued_source == FOLLOW_UP_SOURCE_EVOLUTION_SELF_CHECK

    # 3) DeepAgent resolves source via controller OR fallback tag, and writes ordered OutputSchema markers.
    assert DeepAgent._resolve_follow_up_source(enqueued_prompt, controller=controller) == (
        FOLLOW_UP_SOURCE_EVOLUTION_SELF_CHECK
    )
    assert DeepAgent._resolve_follow_up_source(f"{UNIFIED_EVOLUTION_FOLLOW_UP_TAG}\ncheck") == (
        FOLLOW_UP_SOURCE_EVOLUTION_SELF_CHECK
    )
    assert DeepAgent._resolve_follow_up_source("ordinary follow-up") is None

    emitted_chunks: list[Any] = []

    class _StreamSession:
        async def write_stream(self, chunk: Any) -> None:
            emitted_chunks.append(chunk)

    stream_session = _StreamSession()
    await DeepAgent._write_follow_up_round_boundary(
        stream_session,
        phase="start",
        source=FOLLOW_UP_SOURCE_EVOLUTION_SELF_CHECK,
    )
    await DeepAgent._write_follow_up_round_boundary(
        stream_session,
        phase="end",
        source=FOLLOW_UP_SOURCE_EVOLUTION_SELF_CHECK,
    )
    assert [c.type for c in emitted_chunks] == [
        FOLLOW_UP_ROUND_BOUNDARY_EVENT,
        FOLLOW_UP_ROUND_BOUNDARY_EVENT,
    ]
    assert emitted_chunks[0].payload == {
        "phase": "start",
        "source": FOLLOW_UP_SOURCE_EVOLUTION_SELF_CHECK,
    }
    assert emitted_chunks[1].payload == {
        "phase": "end",
        "source": FOLLOW_UP_SOURCE_EVOLUTION_SELF_CHECK,
    }
    await manager.aclose()


@pytest.mark.asyncio
async def test_manager_aclose_preserves_state_on_timeout_and_bounds_queue_and_eviction():
    """P0/P1/P2 regressions: non-destructive aclose on timeout, queue limit, LRU cascade, _project_window, lang sync."""
    processor = TrajectorySpanProcessor()
    agent = _FakeAgent(language="cn")
    manager = EvolutionManager(trajectory_span_processor=processor, language="cn")
    # Shrink runner queue limit to 2 for deterministic queue_full check.
    manager._runner._max_pending_per_module = 2
    ask_mod = _FakeAskModule("ask_guard", should_signal=False)
    await configure_unified_evolution_runtime(agent, manager=manager, modules=[ask_mod])
    unified_rail = agent.find_rails_by_type((UnifiedEvolutionRail,))[0]

    # 1) _project_window reads directly from SharedTrajectoryHub.
    scope_key = ("agent", "sess-pw", "")
    capture = SimpleNamespace(scope_key=scope_key, session_id="sess-pw", member_id=None, team_id=None)
    unified_rail._merge_clean_increment(capture, _make_trajectory("0" * 15 + "a"))
    assert unified_rail._project_window(capture) is not None

    # 2) update_language("en") updates registry language and rebinds agent bindings.
    sync_calls: list[str] = []
    orig_sync = manager.registry.sync_after_reload

    def _track_sync(*, manager, agent):
        sync_calls.append(manager.language)
        return orig_sync(manager=manager, agent=agent)

    manager.registry.sync_after_reload = _track_sync  # type: ignore[method-assign]
    manager.update_language("en")
    assert sync_calls == ["en"]
    assert manager.language == "en"

    # 3) SharedTrajectoryHub LRU eviction cascades into registry history attachments.
    manager.trajectory_hub._max_sessions = 2
    manager.registry.record_module_history_attachment("ask_guard", "sess-1", "sec-1")
    manager.trajectory_hub.on_before_invoke(("agent", "sess-1", ""), session_id="sess-1")
    manager.trajectory_hub.on_before_invoke(("agent", "sess-2", ""), session_id="sess-2")
    manager.trajectory_hub.on_before_invoke(("agent", "sess-3", ""), session_id="sess-3")
    assert manager.registry.get_module_history_attachments("ask_guard", session_id="sess-1") == set()

    # 4) SilentTaskRunner enforces max_pending_per_module and rejects overflow cleanly.
    gate_ev = asyncio.Event()

    async def _blocking_job() -> None:
        await gate_ev.wait()

    r1 = manager.dispatch_silent("ask_guard", _blocking_job, task_label="j1")
    r2 = manager.dispatch_silent("ask_guard", _blocking_job, task_label="j2")
    r3 = manager.dispatch_silent("ask_guard", _blocking_job, task_label="j3")
    assert r1.accepted is True
    assert r2.accepted is True
    assert r3.accepted is False
    assert r3.status == "rejected_queue_full"

    # 5) EvolutionManager.aclose() does NOT wipe registry/modules when aclose_all raises TimeoutError.
    orig_aclose_all = manager._runner.aclose_all

    async def _raise_timeout(*, timeout=30.0, grace_timeout=5.0):
        del timeout, grace_timeout
        raise TimeoutError("stubborn writer still running")

    manager._runner.aclose_all = _raise_timeout  # type: ignore[method-assign]
    with pytest.raises(TimeoutError, match="stubborn writer"):
        await manager.aclose(timeout=0.05, grace_timeout=0.05)
    assert manager.get_module("ask_guard") is ask_mod
    assert manager.attached_agent is agent

    # Restore runner and finish cleanly.
    manager._runner.aclose_all = orig_aclose_all  # type: ignore[method-assign]
    gate_ev.set()
    await manager.aclose(timeout=2.0, grace_timeout=1.0)
    assert manager.get_module("ask_guard") is None


@pytest.mark.asyncio
async def test_unregister_timeout_retains_module_subagent_rebind_and_enqueue_guard():
    """Verify runner default queue >= 50, non-destructive unregister timeout, subagent rebind cleanup, and enqueue guard."""
    from openjiuwen.core.single_agent.schema.agent_card import AgentCard

    processor = TrajectorySpanProcessor()
    agent = _FakeAgent(language="cn")
    manager = EvolutionManager(trajectory_span_processor=processor, language="cn")
    # Default queue limit >= 50 so diagnosis MAX_SIGNALS=50 never drops signals.
    assert manager._runner._max_pending_per_module >= 50

    class _DynamicSubagentMod(_FakeAskModule):
        def __init__(self) -> None:
            super().__init__("dyn_sub", should_signal=True)
            self.include_subagent = True
            self.resets: list[bool] = []

        def get_subagents(self, context):
            del context
            if not self.include_subagent:
                return ()
            return (
                SubAgentConfig(
                    agent_card=AgentCard(name="dyn_reviewer", description="temp"),
                    system_prompt="review",
                ),
            )

        def on_check_completed(self, session_id: str, *, triggered_fallback: bool = False) -> None:
            del session_id
            self.resets.append(triggered_fallback)

    mod = _DynamicSubagentMod()
    await configure_unified_evolution_runtime(agent, manager=manager, modules=[mod])
    unified_rail = agent.find_rails_by_type((UnifiedEvolutionRail,))[0]
    assert [s.agent_card.name for s in agent.deep_config.subagents] == ["dyn_reviewer"]

    # 1) Rebinding after subagent removal cleans up stale subagent from agent.deep_config.subagents.
    mod.include_subagent = False
    manager.registry.bind_module_to_agent(mod, manager=manager, agent=agent)
    assert agent.deep_config.subagents == []

    # 2) Failed fallback enqueue (no _loop_controller) must NOT reset module check counters.
    agent._loop_controller = None
    session = SimpleNamespace(get_session_id=lambda: "sess-no-ctrl", get_agent_id=lambda: "agent-1")
    await unified_rail._on_after_task_iteration(
        AgentCallbackContext(agent=agent, session=session, inputs=SimpleNamespace(result={"output": "Done."})),
        trajectory=None,
    )
    assert mod.resets == []
    # extract_turn_summary registered sess-no-ctrl into _session_lru.
    assert "sess-no-ctrl" in manager.trajectory_hub._session_lru

    # 3) unregister_module retains module if aclose_module raises TimeoutError, allowing clean retry.
    orig_aclose_mod = manager._runner.aclose_module

    async def _fail_once(module_id: str, *, timeout=30.0, grace_timeout=5.0):
        del module_id, timeout, grace_timeout
        raise TimeoutError("still draining")

    manager._runner.aclose_module = _fail_once  # type: ignore[method-assign]
    with pytest.raises(TimeoutError, match="still draining"):
        await manager.unregister_module("dyn_sub")
    assert manager.get_module("dyn_sub") is mod

    manager._runner.aclose_module = orig_aclose_mod  # type: ignore[method-assign]
    assert await manager.unregister_module("dyn_sub") is True
    assert manager.get_module("dyn_sub") is None
    await manager.aclose()


@pytest.mark.asyncio
async def test_unified_rail_interrupt_resume_runs_trigger_gate_and_enqueues_fallback():
    """An ask_user interrupt followed by InteractiveInput resume must still evaluate trigger_gate."""
    from openjiuwen.core.session import InteractiveInput
    from openjiuwen.harness.task_loop.loop_queues import FOLLOW_UP_SOURCE_EVOLUTION_SELF_CHECK

    processor = TrajectorySpanProcessor()
    agent = _FakeAgent(language="cn")

    class _SourceCapturingController:
        def __init__(self) -> None:
            self.entries: list[tuple[str, str | None]] = []

        def enqueue_follow_up(self, msg: str, *, source: str | None = None) -> None:
            self.entries.append((msg, source))

    controller = _SourceCapturingController()
    agent._loop_controller = controller
    manager = EvolutionManager(trajectory_span_processor=processor, language="cn")
    mod = _FakeAskModule("ask_resume_mod", should_signal=True)
    await configure_unified_evolution_runtime(agent, manager=manager, modules=[mod])
    unified_rail = agent.find_rails_by_type((UnifiedEvolutionRail,))[0]
    session = SimpleNamespace(get_session_id=lambda: "sess-ask-resume", get_agent_id=lambda: "agent-1")

    # First half: normal invoke pauses on ask_user interrupt.
    ctx_first = AgentCallbackContext(
        agent=agent,
        session=session,
        inputs=InvokeInputs(conversation_id="sess-ask-resume", query="处理 6 个文件"),
    )
    await unified_rail.before_invoke(ctx_first)
    await unified_rail._on_after_task_iteration(
        AgentCallbackContext(
            agent=agent,
            session=session,
            inputs=SimpleNamespace(result={"result_type": "interrupt", "output": ""}),
        ),
        trajectory=None,
    )
    ctx_first.inputs.result = {"result_type": "interrupt", "output": ""}
    await unified_rail.after_invoke(ctx_first)
    assert controller.entries == []
    assert manager.trajectory_hub._session_turn_counts.get("sess-ask-resume", 0) == 0

    # Second half: InteractiveInput resume bypasses task_loop (no AFTER_TASK_ITERATION) and finishes.
    ctx_resume = AgentCallbackContext(
        agent=agent,
        session=session,
        inputs=InvokeInputs(
            conversation_id="sess-ask-resume",
            query=InteractiveInput(raw_inputs="确认继续"),
        ),
    )
    await unified_rail.before_invoke(ctx_resume)
    ctx_resume.inputs.result = {"result_type": "answer", "output": "已完成全部文件处理。"}
    await unified_rail.after_invoke(ctx_resume)

    assert manager.trajectory_hub._session_turn_counts.get("sess-ask-resume") == 1
    assert len(controller.entries) == 1
    prompt_text, source_tag = controller.entries[0]
    assert UNIFIED_EVOLUTION_FOLLOW_UP_TAG in prompt_text
    assert source_tag == FOLLOW_UP_SOURCE_EVOLUTION_SELF_CHECK
    await manager.aclose()


def test_deep_agent_resume_follow_up_work_consumes_enqueued_self_check():
    """DeepAgent._build_resume_follow_up_work schedules follow-ups enqueued during AFTER_INVOKE."""
    from openjiuwen.core.session import InteractiveInput
    from openjiuwen.harness.deep_agent import DeepAgent
    from openjiuwen.harness.task_loop.event_manager import RoundWorkItem
    from openjiuwen.harness.task_loop.loop_queues import (
        FOLLOW_UP_SOURCE_EVOLUTION_SELF_CHECK,
        LoopQueues,
    )

    queues = LoopQueues()
    followup_prompt = f"<{UNIFIED_EVOLUTION_FOLLOW_UP_TAG}>\ncheck\n</{UNIFIED_EVOLUTION_FOLLOW_UP_TAG}>"
    queues.push_follow_up(followup_prompt, source=FOLLOW_UP_SOURCE_EVOLUTION_SELF_CHECK)

    class _FakeState:
        def __init__(self) -> None:
            self.stop_condition_state = None
            self.pending_follow_ups: list[str] = []

    state = _FakeState()
    coordinator = SimpleNamespace(
        iterations=0,
        last_result=None,
        is_aborted=False,
        increment_iteration=lambda: None,
        set_last_result=lambda _r: None,
        get_state=lambda: {"iterations": 1},
        should_continue=lambda: True,
    )
    agent = DeepAgent.__new__(DeepAgent)
    agent._moa_scope_owner = None
    agent.load_state = lambda _s: state
    agent.save_state = lambda _s, _st: None

    work = RoundWorkItem.user(
        request_id="req-resume-1",
        inputs={"query": InteractiveInput(raw_inputs="yes"), "conversation_id": "sess-1"},
        reset_loop=False,
    )
    next_work = agent._build_resume_follow_up_work(
        work=work,
        result={"result_type": "answer", "output": "Done."},
        session=SimpleNamespace(),
        coordinator=coordinator,
        controller=SimpleNamespace(drain_follow_up=queues.drain_follow_up),
    )
    assert next_work is not None
    assert next_work.is_follow_up is True
    assert next_work.request_id == "req-resume-1"
    assert next_work.query == followup_prompt

    # Empty queue produces None (no spurious task continuation on resume).
    assert (
        agent._build_resume_follow_up_work(
            work=work,
            result={"result_type": "answer", "output": "Done."},
            session=SimpleNamespace(),
            coordinator=coordinator,
            controller=SimpleNamespace(drain_follow_up=queues.drain_follow_up),
        )
        is None
    )


@pytest.mark.asyncio
async def test_update_language_defers_binding_resync_during_pending_interrupt_and_decouples_approval_language():
    """Language change during a pending interrupt must not rebuild tools until resume completes."""
    from openjiuwen.core.foundation.llm import AssistantMessage
    from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
    from openjiuwen.core.single_agent.interrupt.response import (
        InterruptKind,
        InterruptRequest,
    )
    from openjiuwen.core.single_agent.interrupt.state import (
        INTERRUPTION_KEY,
        ToolInterruptEntry,
        ToolInterruptionState,
    )

    processor = TrajectorySpanProcessor()
    agent = _FakeAgent(language="en")
    manager = EvolutionManager(trajectory_span_processor=processor, language="en")
    ask_mod = _FakeAskModule("ask_lang_guard", should_signal=False)
    await configure_unified_evolution_runtime(agent, manager=manager, modules=[ask_mod])

    sync_calls: list[str] = []
    orig_sync = manager.registry.sync_after_reload

    def _track_sync(*, manager, agent):
        sync_calls.append(manager.language)
        return orig_sync(manager=manager, agent=agent)

    manager.registry.sync_after_reload = _track_sync  # type: ignore[method-assign]

    # Updating approval card language alone must not rebind tool schemas.
    manager.set_approval_language("cn")
    assert manager.interrupt_rail.language == "cn"
    assert sync_calls == []

    # Attach a live pending evolution approval interrupt on agent.loop_session.
    tc = ToolCall(id="tc-1", type="function", name="evolve_skill_experiences", arguments="{}")
    pending_state = ToolInterruptionState(
        ai_message=AssistantMessage(content="", tool_calls=[tc]),
        iteration=1,
        interrupted_tools={
            "tc-1": ToolInterruptEntry(
                tool_call=tc,
                interrupt_requests={
                    "tc-1": InterruptRequest(
                        message="Approve?",
                        interrupt_id="intr-1",
                        interrupt_kind=InterruptKind.SKILL_EVOLUTION_APPROVAL,
                    )
                },
            )
        },
    )
    agent.loop_session = SimpleNamespace(
        get_state=lambda key: pending_state if key == INTERRUPTION_KEY else None
    )

    # Mid-resume language flip defers binding re-sync so deferred tool fingerprints stay valid.
    synced = manager.update_language("cn", sync_interrupt_rail=False)
    assert synced is False
    assert manager.language == "cn"
    assert manager.language_sync_pending is True
    assert manager.interrupt_rail.language == "cn"
    assert sync_calls == []

    # Once the interrupt clears, the next normal turn flushes the deferred binding sync.
    agent.loop_session = SimpleNamespace(get_state=lambda _key: None)
    synced_after = manager.update_language("cn", sync_interrupt_rail=False)
    assert synced_after is True
    assert manager.language_sync_pending is False
    assert sync_calls == ["cn"]

    # State inspection errors on loop_session must never break update_language.
    def _boom(_key):
        raise RuntimeError("session closed")

    agent.loop_session = SimpleNamespace(get_state=_boom)
    synced_on_err = manager.update_language("en", sync_interrupt_rail=False)
    assert synced_on_err is True
    assert manager.language == "en"
    assert manager.language_sync_pending is False
    assert sync_calls == ["cn", "en"]

    await manager.aclose()









