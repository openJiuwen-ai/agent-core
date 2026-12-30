# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for TTSEEvolutionModule (Plan A) under EvolutionManager."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from openjiuwen.agent_evolving.trajectory.processor import TrajectorySpanProcessor
from openjiuwen.agent_evolving.ttse.config import TTSEConfig
from openjiuwen.agent_evolving.ttse.success import SuccessDetector, SuccessOutcome
from openjiuwen.core.foundation.tool import ToolExposure
from openjiuwen.core.single_agent.rail.base import (
    AgentCallbackContext,
    InvokeInputs,
    ModelCallInputs,
    RunKind,
)
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.harness.prompts.builder import PromptMode, SystemPromptBuilder
from openjiuwen.harness.prompts.sections import SectionName
from openjiuwen.harness.rails.evolution import (
    EvolutionManager,
    ExplicitTriggerRequest,
    SKILL_CREATE_MODULE_ID,
    SKILL_EVOLUTION_MODULE_ID,
    SkillCreateModule,
    SkillEvolutionModule,
    TTSEEvolutionModule,
    TTSE_COMMIT_TOOL_NAME,
    TTSE_MODULE_ID,
    UnifiedEvolutionRail,
    configure_unified_evolution_runtime,
)
from openjiuwen.harness.rails.evolution.manager.modules import ttse as ttse_module_impl
from openjiuwen.harness.rails.evolution.manager.types import (
    MaintenanceContext,
    TurnSignalSummary,
)


class _DummyAbilityManager:
    def __init__(self) -> None:
        self.items: dict[str, tuple[object, object]] = {}

    def add_ability(self, card, tool) -> None:
        self.items[card.name] = (card, tool)

    def remove_ability(self, name: str) -> None:
        self.items.pop(name, None)

    def get(self, name: str):
        entry = self.items.get(name)
        return entry[0] if entry is not None else None


class _DummyAttachmentManager:
    def __init__(self) -> None:
        self.sections: dict[tuple[str, str], dict[str, object]] = {}
        self.cleared: list[tuple[str, str]] = []

    async def add_section(self, *, session_id: str, section: str, content: str, **kwargs) -> None:
        self.sections[(session_id, section)] = {"content": content, **kwargs}

    async def clear_section(self, *, session_id: str, section: str) -> None:
        self.sections.pop((session_id, section), None)
        self.cleared.append((session_id, section))


class _DummyLoopController:
    def __init__(self) -> None:
        self.follow_ups: list[str] = []

    def enqueue_follow_up(self, msg: str) -> None:
        self.follow_ups.append(msg)


class _DummyAgent:
    def __init__(self, *, language: str = "cn") -> None:
        self.card = AgentCard(id="agent-ttse-test", name="main")
        self.ability_manager = _DummyAbilityManager()
        self.prompt_attachment_manager = _DummyAttachmentManager()
        self.deep_config = SimpleNamespace(subagents=[])
        self.system_prompt_builder = SystemPromptBuilder(language=language, mode=PromptMode.FULL)
        self._loop_controller = _DummyLoopController()
        self._pending_rails: list[object] = []
        self._registered_rails: list[object] = []

    def add_rail(self, rail) -> None:
        self._pending_rails.append(rail)

    async def register_rail(self, rail) -> None:
        rail.init(self)
        self._registered_rails.append(rail)

    def find_rails_by_type(self, rail_types: tuple[type, ...]):
        return [r for r in [*self._registered_rails, *self._pending_rails] if isinstance(r, rail_types)]

    def strip_rails_by_type(self, rail_types: tuple[type, ...]) -> int:
        before = len(self._registered_rails) + len(self._pending_rails)
        for r in list(self._registered_rails):
            if isinstance(r, rail_types):
                r.uninit(self)
        self._registered_rails = [r for r in self._registered_rails if not isinstance(r, rail_types)]
        self._pending_rails = [r for r in self._pending_rails if not isinstance(r, rail_types)]
        return before - (len(self._registered_rails) + len(self._pending_rails))


class _DummySession:
    def __init__(self, session_id: str = "sess-ttse") -> None:
        self._session_id = session_id

    def get_session_id(self) -> str:
        return self._session_id

    def get_agent_id(self) -> str:
        return "agent-ttse-test"


class _StaticDetector(SuccessDetector):
    def __init__(self, outcome: str = "success", score: float = 1.0) -> None:
        self._outcome = outcome
        self._score = score

    async def detect(self, trajectory, messages, *, ctx=None, snapshot=None) -> SuccessOutcome:
        del trajectory, messages, ctx, snapshot
        return SuccessOutcome(outcome=self._outcome, score=self._score, reason="static-test")


def _emit_llm_span(processor: TrajectorySpanProcessor, *, session_id: str, user_text: str, assistant_text: str) -> None:
    span = SimpleNamespace(
        name="llm.call",
        context=SimpleNamespace(trace_id=0x2001, span_id=0x1001),
        parent=None,
        start_time=1_000_000,
        end_time=2_000_000,
        status=SimpleNamespace(status_code=SimpleNamespace(name="OK")),
        attributes={
            "gen_ai.conversation.id": session_id,
            "gen_ai.operation.name": "chat",
            "openjiuwen.trajectory.record.kind": "inference",
            "gen_ai.input.messages": json.dumps([{"role": "user", "content": user_text}]),
            "gen_ai.output.messages": json.dumps([{"role": "assistant", "content": assistant_text}]),
        },
    )
    processor.on_end(span)


@pytest.mark.asyncio
async def test_ttse_module_coexists_with_skill_modules_and_registers_silent_direct_tools(tmp_path: Path):
    processor = TrajectorySpanProcessor()
    agent = _DummyAgent(language="cn")
    llm = MagicMock()
    store_path = str(tmp_path / "bank.json")

    manager = EvolutionManager(trajectory_span_processor=processor, language="cn")
    skill_evo = SkillEvolutionModule(str(tmp_path), llm=llm, model="mock-model", language="cn")
    skill_create = SkillCreateModule(str(tmp_path), language="cn")
    ttse_mod = TTSEEvolutionModule(
        llm=llm,
        model="mock-model",
        ttse_config=TTSEConfig(store_path=store_path, evolve_enabled=True, inject_enabled=True),
        success_detector=_StaticDetector(),
        language="cn",
    )

    await configure_unified_evolution_runtime(
        agent,
        manager=manager,
        modules=[skill_evo, skill_create, ttse_mod],
    )

    # Both TTSE tools are DIRECT; only commit_ttse_induction is internal_silent.
    assert "ttse_consult" in agent.ability_manager.items
    assert TTSE_COMMIT_TOOL_NAME in agent.ability_manager.items
    consult_card, _ = agent.ability_manager.items["ttse_consult"]
    commit_card, _ = agent.ability_manager.items[TTSE_COMMIT_TOOL_NAME]
    assert consult_card.exposure == ToolExposure.DIRECT
    assert commit_card.exposure == ToolExposure.DIRECT
    assert manager.silent_tool_names == {TTSE_COMMIT_TOOL_NAME}

    # Single unified routing section covers all three modules, plus TTSE_FACTS_TIPS and catalog attachment.
    unified_rail = agent.find_rails_by_type((UnifiedEvolutionRail,))[0]
    session = _DummySession("sess-coexist")
    await unified_rail.before_model_call(AgentCallbackContext(agent=agent, session=session, inputs=SimpleNamespace()))

    routing = agent.system_prompt_builder.get_section(SectionName.UNIFIED_EVOLUTION_ROUTING)
    assert routing is not None
    rendered = routing.render("cn")
    assert f"[{SKILL_EVOLUTION_MODULE_ID}]" in rendered
    assert f"[{SKILL_CREATE_MODULE_ID}]" in rendered
    assert f"[{TTSE_MODULE_ID}]" in rendered
    assert TTSE_COMMIT_TOOL_NAME in rendered
    assert agent.system_prompt_builder.get_section(SectionName.TTSE_FACTS_TIPS) is not None
    assert agent.system_prompt_builder.get_section(SectionName.TTSE_REVIEW_PROTOCOL) is None
    assert ("sess-coexist", "ttse_catalog") in agent.prompt_attachment_manager.sections

    await manager.aclose()


@pytest.mark.asyncio
async def test_ttse_commit_tool_freezes_invoke_window_writes_bank_and_suppresses_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    processor = TrajectorySpanProcessor()
    agent = _DummyAgent(language="cn")
    llm = MagicMock()
    store_path = str(tmp_path / "bank.json")

    induce_calls: list[dict[str, object]] = []

    async def _fake_induce(**kwargs):
        induce_calls.append(kwargs)
        return (["API requires header X-Tenant-Id"], ["Prefer rg over grep for repo search"])

    async def _fake_classify(**kwargs):
        return {text: "environment" for text, _ in kwargs["items"]}

    monkeypatch.setattr(ttse_module_impl, "induce", _fake_induce)
    monkeypatch.setattr(ttse_module_impl, "classify_rules", _fake_classify)

    manager = EvolutionManager(trajectory_span_processor=processor, language="cn")
    ttse_mod = TTSEEvolutionModule(
        llm=llm,
        model="mock-model",
        ttse_config=TTSEConfig(store_path=store_path, evolve_enabled=True, inject_enabled=True),
        success_detector=_StaticDetector("success", 1.0),
        review_interval=1,
        async_evolution=True,
        language="cn",
    )
    await configure_unified_evolution_runtime(agent, manager=manager, modules=[ttse_mod])
    unified_rail = agent.find_rails_by_type((UnifiedEvolutionRail,))[0]

    session = _DummySession("sess-commit")
    invoke_ctx = AgentCallbackContext(
        agent=agent,
        session=session,
        inputs=InvokeInputs(conversation_id="sess-commit", query="configure tenant header"),
    )
    await unified_rail.before_invoke(invoke_ctx)
    _emit_llm_span(
        processor,
        session_id="sess-commit",
        user_text="configure tenant header",
        assistant_text="Added X-Tenant-Id header and verified.",
    )
    await unified_rail.after_model_call(
        AgentCallbackContext(agent=agent, session=session, inputs=ModelCallInputs())
    )

    # Call the bound commit_ttse_induction tool directly (simulating Main Agent mid-turn call).
    _, commit_tool = agent.ability_manager.items[TTSE_COMMIT_TOOL_NAME]
    raw_receipt = await commit_tool.invoke({}, _tool_callback_context=AgentCallbackContext(agent=agent, session=session))
    receipt = json.loads(raw_receipt)
    assert receipt["success"] is True
    assert receipt["status"] == "started"

    # Wait for background SilentTaskRunner to finish writing the bank.
    for _ in range(50):
        if manager.runner.active_task_count(TTSE_MODULE_ID) == 0:
            break
        await asyncio.sleep(0.02)

    assert len(induce_calls) == 1
    assert induce_calls[0]["task_prompt"] == "configure tenant header"
    assert "API requires header X-Tenant-Id" in ttse_mod.ttse_store.facts_texts()
    assert "Prefer rg over grep for repo search" in ttse_mod.ttse_store.tips_texts()

    # Fallback follow-up must be suppressed because TTSE was already silently dispatched in-turn.
    await unified_rail._on_after_task_iteration(
        AgentCallbackContext(agent=agent, session=session, inputs=SimpleNamespace(result={"output": "Done."})),
        trajectory=None,
    )
    assert agent._loop_controller.follow_ups == []

    await unified_rail.after_invoke(invoke_ctx)
    await manager.aclose()


@pytest.mark.asyncio
async def test_ttse_commit_skips_background_heartbeat_runs(tmp_path: Path):
    processor = TrajectorySpanProcessor()
    agent = _DummyAgent(language="cn")
    manager = EvolutionManager(trajectory_span_processor=processor, language="cn")
    ttse_mod = TTSEEvolutionModule(
        llm=MagicMock(),
        model="mock-model",
        ttse_config=TTSEConfig(store_path=str(tmp_path / "bank.json")),
        success_detector=_StaticDetector(),
    )
    await configure_unified_evolution_runtime(agent, manager=manager, modules=[ttse_mod])
    unified_rail = agent.find_rails_by_type((UnifiedEvolutionRail,))[0]

    session = _DummySession("heartbeat_1")
    hb_ctx = AgentCallbackContext(
        agent=agent,
        session=session,
        inputs=InvokeInputs(conversation_id="heartbeat_1", query="heartbeat check"),
        extra={"run_kind": RunKind.HEARTBEAT},
    )
    await unified_rail.before_invoke(hb_ctx)
    result = await ttse_mod.commit_current_invoke(ctx=hb_ctx)
    assert result["success"] is False
    assert result["status"] == "skipped"

    await unified_rail.after_invoke(hb_ctx)
    await manager.aclose()


@pytest.mark.asyncio
async def test_receipted_induction_keeps_the_live_bank_isolated_until_commit(tmp_path, monkeypatch):
    bank = tmp_path / "bank.json"
    module = TTSEEvolutionModule(
        llm=MagicMock(),
        model="mock-model",
        ttse_config=TTSEConfig(store_path=str(bank), evolve_enabled=True, batch_size=1),
        success_detector=_StaticDetector("success", 1.0),
    )
    live = module.ttse_store
    tip = "Check the delimiter before parsing."
    induce = AsyncMock(return_value=([], [tip]))
    monkeypatch.setattr(ttse_module_impl, "induce", induce)
    monkeypatch.setattr(ttse_module_impl, "classify_rules", AsyncMock(return_value={tip: "tooling"}))
    snapshot = {
        "messages": [
            {"role": "user", "content": "Parse the CSV"},
            {"role": "tool", "name": "read_file", "content": "a,b"},
            {"role": "assistant", "content": "Found two fields."},
        ],
        "ttse_receipt": "team/round/analyst",
        "ttse_role_note": "Member evidence only",
        "ttse_capabilities": "read_file",
    }
    await module.induce_from_external_snapshot({**snapshot, "ttse_active": lambda: False})
    assert module.ttse_store is live and not live.tips_texts()
    assert not bank.exists()
    await module.induce_from_external_snapshot(snapshot)
    await module.induce_from_external_snapshot(snapshot)
    assert module.ttse_store is live
    assert live.tips_texts() == [tip]
    assert induce.await_count == 2
    assert induce.await_args.kwargs["capabilities"] == "Member evidence only\nread_file"
    receipts = json.loads(bank.read_text(encoding="utf-8"))["receipts"]
    assert receipts["team/round/analyst"]["tips"] == [tip]
    await module.aclose()


@pytest.mark.asyncio
async def test_ttse_fail_path_blames_consulted_rule_and_retires_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    store_path = str(tmp_path / "bank.json")
    ttse_mod = TTSEEvolutionModule(
        llm=MagicMock(),
        model="mock-model",
        ttse_config=TTSEConfig(store_path=store_path, evolve_enabled=True, inject_enabled=True),
        success_detector=_StaticDetector("fail", 0.0),
    )
    await ttse_mod.ttse_store.add_tip("Use deprecated --legacy-flag when building")

    async def _fake_blame(**kwargs):
        assert kwargs["n_rules"] == 1
        return (1, "Flag was removed in v2")

    async def _fake_induce(**kwargs):
        assert kwargs["outcome"] == "fail"
        return ([], ["Use --v2-flag when building"])

    async def _fake_classify(**kwargs):
        return {text: "tooling" for text, _ in kwargs["items"]}

    monkeypatch.setattr(ttse_module_impl, "blame", _fake_blame)
    monkeypatch.setattr(ttse_module_impl, "induce", _fake_induce)
    monkeypatch.setattr(ttse_module_impl, "classify_rules", _fake_classify)

    snapshot = {
        "messages": [
            {"role": "user", "content": "build the project"},
            {
                "role": "tool",
                "name": "ttse_consult",
                "content": "# TIP\n1. Use deprecated --legacy-flag when building\n",
            },
            {"role": "assistant", "content": "Build failed with unknown flag --legacy-flag"},
        ],
        "ttse_task_query": "build the project",
        "ttse_score": 0.0,
        "ttse_capabilities": "tools: bash",
    }
    await ttse_mod.induce_from_external_snapshot(snapshot)

    assert "Use deprecated --legacy-flag when building" not in ttse_mod.ttse_store.tips_texts()
    assert "Use --v2-flag when building" in ttse_mod.ttse_store.tips_texts()
    assert len(ttse_mod.ttse_store.retired) == 1


@pytest.mark.asyncio
async def test_ttse_review_interval_hot_config_toggle_and_unregister_cleanup(tmp_path: Path):
    processor = TrajectorySpanProcessor()
    agent = _DummyAgent(language="cn")
    manager = EvolutionManager(trajectory_span_processor=processor, language="cn")
    ttse_mod = TTSEEvolutionModule(
        llm=MagicMock(),
        model="mock-model",
        ttse_config=TTSEConfig(store_path=str(tmp_path / "bank.json"), evolve_enabled=True, inject_enabled=True),
        review_interval=3,
    )
    await configure_unified_evolution_runtime(agent, manager=manager, modules=[ttse_mod])
    unified_rail = agent.find_rails_by_type((UnifiedEvolutionRail,))[0]
    session = _DummySession("sess-toggle")

    # Review interval=3 triggers only on the 3rd turn and resets on check completion.
    summary = TurnSignalSummary(
        session_id="sess-toggle",
        scope_key=("agent", "sess-toggle", ""),
        turn_index=1,
        turns_since_last_check=1,
        is_follow_up=False,
        run_kind="",
        invoke_tool_calls=1,
        has_execution_failure=False,
    )
    assert ttse_mod.evaluate_trigger_signal(summary).should_trigger is False
    assert ttse_mod.evaluate_trigger_signal(summary).should_trigger is False
    sig3 = ttse_mod.evaluate_trigger_signal(summary)
    assert sig3.should_trigger is True
    assert sig3.reason == "review_interval:3"
    ttse_mod.on_check_completed("sess-toggle", triggered_fallback=True)
    assert ttse_mod.evaluate_trigger_signal(summary).should_trigger is False

    # Initial before_model_call injects guidance and catalog attachment.
    await unified_rail.before_model_call(AgentCallbackContext(agent=agent, session=session, inputs=SimpleNamespace()))
    assert agent.system_prompt_builder.get_section(SectionName.TTSE_FACTS_TIPS) is not None
    assert ("sess-toggle", "ttse_catalog") in agent.prompt_attachment_manager.sections

    # Hot-disable inject_enabled -> removes ttse_consult, removes TTSE_FACTS_TIPS, clears ttse_catalog.
    manager.update_module_config(TTSE_MODULE_ID, {"inject_enabled": False})
    assert "ttse_consult" not in agent.ability_manager.items
    assert TTSE_COMMIT_TOOL_NAME in agent.ability_manager.items
    await unified_rail.before_model_call(AgentCallbackContext(agent=agent, session=session, inputs=SimpleNamespace()))
    assert agent.system_prompt_builder.get_section(SectionName.TTSE_FACTS_TIPS) is None
    assert ("sess-toggle", "ttse_catalog") not in agent.prompt_attachment_manager.sections

    # Hot-disable evolve_enabled -> removes commit_ttse_induction and routing profile.
    manager.update_module_config(TTSE_MODULE_ID, {"evolve_enabled": False})
    assert TTSE_COMMIT_TOOL_NAME not in agent.ability_manager.items
    assert manager.silent_tool_names == set()
    await unified_rail.before_model_call(AgentCallbackContext(agent=agent, session=session, inputs=SimpleNamespace()))
    assert agent.system_prompt_builder.get_section(SectionName.UNIFIED_EVOLUTION_ROUTING) is None

    # Hot-unregister cleans up cleanly.
    assert await manager.unregister_module(TTSE_MODULE_ID) is True
    assert ttse_mod.closing is True
    await manager.aclose()


@pytest.mark.asyncio
async def test_ttse_maintenance_tick_schedules_auto_dream_and_explicit_trigger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    processor = TrajectorySpanProcessor()
    agent = _DummyAgent(language="cn")
    manager = EvolutionManager(trajectory_span_processor=processor, language="cn")
    ttse_mod = TTSEEvolutionModule(
        llm=MagicMock(),
        model="mock-model",
        ttse_config=TTSEConfig(
            store_path=str(tmp_path / "bank.json"),
            dream_enabled=True,
            dream_interval=2,
            dream_min_hours=0.0,
        ),
        success_detector=_StaticDetector("success", 1.0),
    )
    await configure_unified_evolution_runtime(agent, manager=manager, modules=[ttse_mod])

    dream_calls: list[dict[str, object]] = []

    async def _fake_dream_pass(store, config, **kwargs):
        del store, config
        dream_calls.append(kwargs)
        return (SimpleNamespace(skipped=False, added_items=[]), {})

    monkeypatch.setattr(ttse_module_impl, "run_dream_pass", _fake_dream_pass)

    summary = TurnSignalSummary(
        session_id="sess-dream",
        scope_key=("agent", "sess-dream", ""),
        turn_index=1,
        turns_since_last_check=1,
        is_follow_up=False,
        run_kind="",
        invoke_tool_calls=0,
        has_execution_failure=False,
    )
    maint_ctx = MaintenanceContext(
        session_id="sess-dream",
        scope_key=("agent", "sess-dream", ""),
        turn_index=1,
        summary=summary,
        manager=manager,
    )
    await ttse_mod.on_maintenance_tick(maint_ctx)
    assert dream_calls == []
    await ttse_mod.on_maintenance_tick(maint_ctx)

    for _ in range(50):
        if dream_calls and manager.runner.active_task_count(TTSE_MODULE_ID) == 0:
            break
        await asyncio.sleep(0.02)
    assert len(dream_calls) == 1

    # Explicit trigger supports dream/flush/induce_snapshot.
    res = await manager.trigger_explicit(
        TTSE_MODULE_ID,
        ExplicitTriggerRequest(action="dream", session_id="sess-dream"),
    )
    assert res.accepted is True
    assert res.status == "completed"
    assert len(dream_calls) == 2

    await manager.aclose()


@pytest.mark.asyncio
async def test_ttse_skips_system_reminder_when_extracting_query_and_avoids_noop_rebind(tmp_path: Path):
    processor = TrajectorySpanProcessor()
    agent = _DummyAgent(language="cn")
    manager = EvolutionManager(trajectory_span_processor=processor, language="cn")
    ttse_mod = TTSEEvolutionModule(
        llm=MagicMock(),
        model="mock-model",
        ttse_config=TTSEConfig(store_path=str(tmp_path / "bank.json"), evolve_enabled=True, inject_enabled=True),
    )
    await configure_unified_evolution_runtime(agent, manager=manager, modules=[ttse_mod])

    # Trailing <system-reminder> user-role attachments must never override the real user query.
    messages = [
        {"role": "user", "content": "debug staging /api/v2/orders 403"},
        {"role": "assistant", "content": "Checking..."},
        {"role": "user", "content": "<system-reminder>\nAvailable skills...\n</system-reminder>"},
    ]
    assert ttse_mod._last_user_text(messages) == "debug staging /api/v2/orders 403"

    # No-op on_config_update must not churn ability_manager / Runner.resource_mgr bindings.
    rebind_calls: list[str] = []
    orig_bind = manager.registry.bind_module_to_agent

    def _spy_bind(*args, **kwargs):
        rebind_calls.append("bind")
        return orig_bind(*args, **kwargs)

    manager.registry.bind_module_to_agent = _spy_bind
    manager.update_module_config(
        TTSE_MODULE_ID,
        {
            "store_path": str(tmp_path / "bank.json"),
            "evolve_enabled": True,
            "inject_enabled": True,
            "review_interval": 5,
        },
    )
    assert rebind_calls == []

    # Changing inject_enabled DOES trigger rebind.
    manager.update_module_config(TTSE_MODULE_ID, {"inject_enabled": False})
    assert rebind_calls == ["bind"]

    await manager.aclose()


@pytest.mark.asyncio
async def test_interrupt_resume_preserves_invoke_local_window_and_ttse_task_query(tmp_path: Path):
    from openjiuwen.agent_evolving.trajectory.model import Trajectory
    from openjiuwen.agent_evolving.trajectory.schema import TRAJECTORY_ID
    from openjiuwen.core.session import InteractiveInput
    from openjiuwen.harness.rails.evolution.manager.types import TrajectoryViewKind

    processor = TrajectorySpanProcessor()
    agent = _DummyAgent(language="cn")
    manager = EvolutionManager(trajectory_span_processor=processor, language="cn")
    ttse_mod = TTSEEvolutionModule(
        llm=MagicMock(),
        model="mock-model",
        ttse_config=TTSEConfig(store_path=str(tmp_path / "bank.json"), evolve_enabled=True, inject_enabled=True),
    )
    await configure_unified_evolution_runtime(agent, manager=manager, modules=[ttse_mod])
    rail = agent.find_rails_by_type((UnifiedEvolutionRail,))[0]

    sess = _DummySession("sess-intr")

    # 1. Normal user turn sets real query and records pre-interrupt tool call.
    ctx_turn = AgentCallbackContext(
        agent=agent,
        inputs=InvokeInputs(query="read workspace env rules and summarize"),
        session=sess,
    )
    await rail.before_invoke(ctx_turn)
    assert ttse_mod._last_real_task_query == "read workspace env rules and summarize"
    capture = rail._resolve_capture(ctx=ctx_turn)
    assert capture is not None
    scope_key = capture.scope_key

    manager.trajectory_hub.record_tool_event(
        session_id="sess-intr",
        tool_name="read_file",
        failed=True,
    )
    traj = Trajectory.from_otlp(
        {
            "resourceSpans": [
                {
                    "resource": {
                        "attributes": [
                            {"key": TRAJECTORY_ID, "value": {"stringValue": "traj-intr"}},
                            {"key": "session_id", "value": {"stringValue": "sess-intr"}},
                        ]
                    },
                    "scopeSpans": [
                        {
                            "spans": [
                                {
                                    "traceId": "0" * 31 + "1",
                                    "spanId": "0" * 15 + "1",
                                    "name": "tool.read_file",
                                    "startTimeUnixNano": "1000",
                                    "endTimeUnixNano": "2000",
                                    "attributes": [],
                                }
                            ]
                        }
                    ],
                }
            ]
        }
    )
    manager.trajectory_hub.merge_increment(
        scope_key,
        traj,
        {TRAJECTORY_ID: "traj-intr", "session_id": "sess-intr"},
    )
    await rail.after_invoke(ctx_turn)

    # 2a. Raw InteractiveInput resume preserves both real query and INVOKE_LOCAL state.
    ctx_resume = AgentCallbackContext(
        agent=agent,
        inputs=InvokeInputs(query=InteractiveInput()),
        session=sess,
    )
    await rail.before_invoke(ctx_resume)
    assert ttse_mod._last_real_task_query == "read workspace env rules and summarize"
    assert manager.trajectory_hub.get_view(scope_key, TrajectoryViewKind.INVOKE_LOCAL) is not None
    await rail.after_invoke(ctx_resume)

    # 2b. Stringified InteractiveInput repr resume also preserves real query and INVOKE_LOCAL state.
    ctx_str_resume = AgentCallbackContext(
        agent=agent,
        inputs=InvokeInputs(
            query="user_inputs={} raw_inputs=None interrupt_answers={'intr_abc': 'session_allow'}",
        ),
        session=sess,
    )
    await rail.before_invoke(ctx_str_resume)
    assert ttse_mod._last_real_task_query == "read workspace env rules and summarize"
    assert manager.trajectory_hub.get_view(scope_key, TrajectoryViewKind.INVOKE_LOCAL) is not None
    summary = manager.trajectory_hub.extract_turn_summary(
        ctx_str_resume,
        scope_key=scope_key,
        session_id="sess-intr",
    )
    assert summary.invoke_tool_calls >= 1
    assert summary.has_execution_failure is True
    await rail.after_invoke(ctx_str_resume)

    # 3. Next normal user turn DOES reset INVOKE_LOCAL and updates query.
    ctx_next = AgentCallbackContext(
        agent=agent,
        inputs=InvokeInputs(query="next user turn"),
        session=sess,
    )
    await rail.before_invoke(ctx_next)
    assert ttse_mod._last_real_task_query == "next user turn"
    assert manager.trajectory_hub.get_view(scope_key, TrajectoryViewKind.INVOKE_LOCAL) is None
    await rail.after_invoke(ctx_next)

    await manager.aclose()


@pytest.mark.asyncio
async def test_unregister_then_aclose_clears_ttse_catalog_and_breaks_cycles(tmp_path: Path):
    """P1-4 & P1-2 regression: uninit() -> aclose() still clears ttse_catalog and breaks reference cycles."""
    processor = TrajectorySpanProcessor()
    agent = _DummyAgent(language="cn")
    manager = EvolutionManager(trajectory_span_processor=processor, language="cn")
    ttse_mod = TTSEEvolutionModule(
        llm=MagicMock(),
        model="mock-model",
        ttse_config=TTSEConfig(store_path=str(tmp_path / "bank.json"), evolve_enabled=True, inject_enabled=True),
    )
    await configure_unified_evolution_runtime(agent, manager=manager, modules=[ttse_mod])
    rail = agent.find_rails_by_type((UnifiedEvolutionRail,))[0]
    sess = _DummySession("sess-teardown")

    await rail.before_model_call(AgentCallbackContext(agent=agent, session=sess, inputs=SimpleNamespace()))
    assert ("sess-teardown", "ttse_catalog") in agent.prompt_attachment_manager.sections

    # Exact host teardown order: uninit (detaches agent) BEFORE manager.aclose().
    rail.uninit(agent)
    assert manager.attached_agent is None
    await manager.aclose()

    assert ("sess-teardown", "ttse_catalog") not in agent.prompt_attachment_manager.sections
    assert manager._rail is None
    assert manager._agent is None
    assert ttse_mod._manager is None


@pytest.mark.asyncio
async def test_ttse_hot_store_path_change_does_not_mutate_shared_old_store(tmp_path: Path):
    """P1-6 regression: hot-changing store_path on one module must not mutate another module's shared store."""
    path_a = str(tmp_path / "bank_a.json")
    path_b = str(tmp_path / "bank_b.json")
    mod_a = TTSEEvolutionModule(
        llm=MagicMock(),
        model="mock-model",
        ttse_config=TTSEConfig(store_path=path_a, evolve_enabled=True, inject_enabled=True),
    )
    mod_b = TTSEEvolutionModule(
        llm=MagicMock(),
        model="mock-model",
        ttse_config=TTSEConfig(store_path=path_a, evolve_enabled=True, inject_enabled=True),
    )
    await mod_a.ttse_store.add_fact("Fact belonging to tenant A")
    assert mod_a.ttse_store is mod_b.ttse_store

    mod_b.on_config_update({"store_path": path_b})
    assert mod_b.ttse_store is not mod_a.ttse_store
    assert mod_a.ttse_config.store_path == path_a
    assert mod_b.ttse_config.store_path == path_b
    assert "Fact belonging to tenant A" in mod_a.ttse_store.facts_texts()
    assert "Fact belonging to tenant A" not in mod_b.ttse_store.facts_texts()


@pytest.mark.asyncio
async def test_multi_session_state_isolation_and_weakref_session_gc(tmp_path: Path):
    """P1-1 & P1-6 regression: weakref session avoids GC pin; concurrent sessions do not clobber each other."""
    import gc

    skill_mod = SkillEvolutionModule(
        skills_dir=str(tmp_path / "skills"),
        llm=MagicMock(),
        model="mock-model",
    )

    class _EphemeralSession:
        def __init__(self, sid: str) -> None:
            self._sid = sid

        def get_session_id(self) -> str:
            return self._sid

    ephemeral = _EphemeralSession("sess-gc")
    skill_mod._store_session_ref("sess-gc", ephemeral)
    assert skill_mod._get_session_ref("sess-gc") is ephemeral
    del ephemeral
    gc.collect()
    assert skill_mod._get_session_ref("sess-gc") is None

    # TTSEEvolutionModule isolates _last_real_task_query across concurrent sessions.
    ttse_mod = TTSEEvolutionModule(
        llm=MagicMock(),
        model="mock-model",
        ttse_config=TTSEConfig(store_path=str(tmp_path / "bank_iso.json"), evolve_enabled=True, inject_enabled=True),
    )
    await ttse_mod.on_before_invoke(
        AgentCallbackContext(agent=None, inputs=InvokeInputs(query="query A"), session=_DummySession("sess-A"))
    )
    await ttse_mod.on_before_invoke(
        AgentCallbackContext(agent=None, inputs=InvokeInputs(query="query B"), session=_DummySession("sess-B"))
    )
    assert ttse_mod._last_real_task_query_by_session["sess-A"] == "query A"
    assert ttse_mod._last_real_task_query_by_session["sess-B"] == "query B"

    # SkillCreateModule isolates _skill_tool_seen across concurrent sessions.
    create_mod = SkillCreateModule(skills_dir=str(tmp_path / "skills"))
    await create_mod.on_before_invoke(
        AgentCallbackContext(agent=None, inputs=InvokeInputs(query="a"), session=_DummySession("sess-A"))
    )
    create_mod._set_bounded(create_mod._skill_tool_seen_by_session, "sess-A", True)
    await create_mod.on_before_invoke(
        AgentCallbackContext(agent=None, inputs=InvokeInputs(query="b"), session=_DummySession("sess-B"))
    )
    assert create_mod._skill_tool_seen_by_session["sess-A"] is True
    assert create_mod._skill_tool_seen_by_session["sess-B"] is False


@pytest.mark.asyncio
async def test_ttse_invoke_trigger_mode_and_trajectory_export_for_bench(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """TTSEEvolutionModule supports trigger_mode='invoke' and opt-in bench trajectory_export_enabled."""
    import json

    export_file = tmp_path / "bench" / "traj.json"
    processor = TrajectorySpanProcessor()
    agent = _DummyAgent(language="cn")
    manager = EvolutionManager(trajectory_span_processor=processor, language="cn")
    ttse_mod = TTSEEvolutionModule(
        llm=MagicMock(),
        model="mock-model",
        ttse_config=TTSEConfig(
            store_path=str(tmp_path / "bank_invoke.json"),
            evolve_enabled=True,
            inject_enabled=True,
            trigger_mode="invoke",
            trajectory_export_enabled=True,
            trajectory_export_path=str(export_file),
        ),
        async_evolution=False,
    )
    await configure_unified_evolution_runtime(agent, manager=manager, modules=[ttse_mod])

    # 1) Invoke mode does not expose commit_ttse_induction or routing profile, keeps ttse_consult.
    assert ttse_mod.trigger_mode == "invoke"
    assert ttse_mod.get_routing_profile("cn") is None
    assert "ttse_consult" in agent.ability_manager.items
    assert TTSE_COMMIT_TOOL_NAME not in agent.ability_manager.items

    # 2) on_turn_completed exports trajectory JSON AND runs passive invoke induction.
    induce_snapshots: list[dict[str, object]] = []

    async def _fake_induce(traj, snapshot):
        del traj
        induce_snapshots.append(snapshot)

    monkeypatch.setattr(ttse_mod, "_safe_run_induction", _fake_induce)
    monkeypatch.setattr(
        ttse_module_impl,
        "trajectory_to_messages",
        lambda _traj, **_kw: [
            {"role": "user", "content": "fix nginx config"},
            {"role": "assistant", "content": "fixed nginx reload"},
        ],
    )

    summary = TurnSignalSummary(
        session_id="sess-inv",
        scope_key=("agent", "sess-inv", ""),
        turn_index=1,
        turns_since_last_check=1,
        is_follow_up=False,
        run_kind="",
        invoke_tool_calls=1,
        has_execution_failure=False,
        invoke_trajectory=object(),  # type: ignore[arg-type]
    )
    assert ttse_mod.evaluate_trigger_signal(summary).should_trigger is False
    await ttse_mod.on_turn_completed(summary)

    assert len(induce_snapshots) == 1
    assert induce_snapshots[0]["ttse_commit_reason"] == "invoke_mode"
    assert export_file.exists()
    exported = json.loads(export_file.read_text(encoding="utf-8"))
    assert exported["ttse_task_query"] == "fix nginx config"
    assert exported["evolve_enabled"] is True
    assert len(exported["messages"]) == 2

    # 3) Follow-up and cron turns skip both export and passive invoke induction.
    induce_snapshots.clear()
    await ttse_mod.on_turn_completed(
        TurnSignalSummary(
            session_id="sess-inv",
            scope_key=("agent", "sess-inv", ""),
            turn_index=1,
            turns_since_last_check=1,
            is_follow_up=True,
            run_kind="",
            invoke_tool_calls=0,
            has_execution_failure=False,
            invoke_trajectory=object(),  # type: ignore[arg-type]
        )
    )
    assert induce_snapshots == []

    # 4) Hot-switching trigger_mode -> "review" dynamically mounts commit_ttse_induction.
    manager.update_module_config(TTSE_MODULE_ID, {"trigger_mode": "review"})
    assert ttse_mod.trigger_mode == "review"
    assert ttse_mod.get_routing_profile("cn") is not None
    assert TTSE_COMMIT_TOOL_NAME in agent.ability_manager.items

    # 5) Sync invoke mode marks silent_dispatched and consult_direct_exposure=False is respected.
    manager.update_module_config(
        TTSE_MODULE_ID,
        {"trigger_mode": "invoke", "consult_direct_exposure": False},
    )
    tool_regs = ttse_mod.get_tools(SimpleNamespace(agent=agent, manager=manager, language="cn", agent_id=None))
    assert any(reg.tool_name == "ttse_consult" and reg.direct_exposure is False for reg in tool_regs)
    await ttse_mod.on_turn_completed(summary)
    assert TTSE_MODULE_ID in manager.trajectory_hub.get_invoke_silent_dispatched("sess-inv")
    await manager.aclose()


@pytest.mark.asyncio
async def test_followup_before_invoke_preserves_invoke_local_and_trims_internal_tag(tmp_path: Path):
    """P0-1 regression: evolution self-check follow-up round keeps prior user INVOKE_LOCAL & trims internal tags."""
    from openjiuwen.agent_evolving.trajectory.messages import _trim_prompt_to_last_user
    from openjiuwen.harness.rails.evolution import TrajectoryViewKind, UNIFIED_EVOLUTION_FOLLOW_UP_TAG

    processor = TrajectorySpanProcessor()
    agent = _DummyAgent(language="cn")
    manager = EvolutionManager(trajectory_span_processor=processor, language="cn")
    ttse_mod = TTSEEvolutionModule(
        llm=MagicMock(),
        model="mock-model",
        ttse_config=TTSEConfig(store_path=str(tmp_path / "bank_p0.json"), evolve_enabled=True, inject_enabled=True),
    )
    await configure_unified_evolution_runtime(agent, manager=manager, modules=[ttse_mod])
    unified_rail = agent.find_rails_by_type((UnifiedEvolutionRail,))[0]
    session = _DummySession("sess-p0")

    # 1) User round populates INVOKE_LOCAL window.
    user_ctx = AgentCallbackContext(
        agent=agent,
        session=session,
        inputs=InvokeInputs(conversation_id="sess-p0", query="debug nginx 502"),
    )
    await unified_rail.before_invoke(user_ctx)
    capture = manager.get_active_capture(session_id="sess-p0")
    assert capture is not None
    _emit_llm_span(
        processor,
        session_id="sess-p0",
        user_text="debug nginx 502",
        assistant_text="fixed nginx upstream port",
    )
    unified_rail._drain_for_hook(user_ctx)
    assert manager.trajectory_hub.get_view(capture.scope_key, TrajectoryViewKind.INVOKE_LOCAL) is not None

    # 2) Follow-up self-check round enters before_invoke (interaction loop) -> MUST preserve INVOKE_LOCAL!
    followup_ctx = AgentCallbackContext(
        agent=agent,
        session=session,
        inputs=InvokeInputs(
            conversation_id="sess-p0",
            query=f"<{UNIFIED_EVOLUTION_FOLLOW_UP_TAG}>\ncheck\n</{UNIFIED_EVOLUTION_FOLLOW_UP_TAG}>",
        ),
    )
    await unified_rail.before_invoke(followup_ctx)
    preserved = manager.trajectory_hub.get_view(capture.scope_key, TrajectoryViewKind.INVOKE_LOCAL)
    assert preserved is not None

    # 3) _trim_prompt_to_last_user skips internal evolution self-check user messages.
    prompt = [
        {"role": "user", "content": "older turn"},
        {"role": "assistant", "content": "older answer"},
        {"role": "user", "content": "debug nginx 502"},
        {"role": "assistant", "content": "fixed nginx upstream port"},
        {"role": "user", "content": f"<{UNIFIED_EVOLUTION_FOLLOW_UP_TAG}>\ncheck\n</{UNIFIED_EVOLUTION_FOLLOW_UP_TAG}>"},
    ]
    trimmed = _trim_prompt_to_last_user(prompt)
    assert trimmed[0]["content"] == "debug nginx 502"
    assert len(trimmed) == 3

    await unified_rail.after_invoke(followup_ctx)
    await unified_rail.after_invoke(user_ctx)
    await manager.aclose()


def _emit_tool_call_llm_span(
    processor: TrajectorySpanProcessor,
    *,
    session_id: str,
    user_text: str,
    tool_name: str,
    span_id: int = 0x1010,
) -> None:
    span = SimpleNamespace(
        name="llm.call",
        context=SimpleNamespace(trace_id=0x2002, span_id=span_id),
        parent=None,
        start_time=1_000_000,
        end_time=2_000_000,
        status=SimpleNamespace(status_code=SimpleNamespace(name="OK")),
        attributes={
            "gen_ai.conversation.id": session_id,
            "gen_ai.operation.name": "chat",
            "openjiuwen.trajectory.record.kind": "inference",
            "gen_ai.input.messages": json.dumps([{"role": "user", "content": user_text}]),
            "gen_ai.output.messages": json.dumps(
                [
                    {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": f"call_{span_id}",
                                "name": tool_name,
                                "arguments": "{}",
                            }
                        ],
                    }
                ]
            ),
        },
    )
    processor.on_end(span)


@pytest.mark.asyncio
async def test_ttse_mid_turn_commit_defers_until_turn_completion_with_final_reply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Mid-turn commit_ttse_induction defers until turn completion so judge sees full final_reply."""
    from openjiuwen.agent_evolving.ttse.trajectory_adapter import extract_final_reply

    processor = TrajectorySpanProcessor()
    agent = _DummyAgent(language="cn")
    store_path = str(tmp_path / "bank_defer.json")
    seen_detects: list[dict[str, object]] = []

    class _RecordingDetector(SuccessDetector):
        async def detect(self, trajectory, messages, *, ctx=None, snapshot=None) -> SuccessOutcome:
            del trajectory, ctx
            reply = extract_final_reply(messages)
            seen_detects.append(
                {
                    "reply": reply,
                    "query": (snapshot or {}).get("ttse_task_query"),
                    "commit_reason": (snapshot or {}).get("ttse_commit_reason"),
                }
            )
            return SuccessOutcome(
                outcome="success" if reply else "fail",
                score=1.0 if reply else 0.0,
                reason="recorded",
            )

    async def _fake_induce(**kwargs):
        return (["CRM CSV uses semicolon delimiter"], [])

    async def _fake_classify(**kwargs):
        return {text: "environment" for text, _ in kwargs["items"]}

    monkeypatch.setattr(ttse_module_impl, "induce", _fake_induce)
    monkeypatch.setattr(ttse_module_impl, "classify_rules", _fake_classify)

    manager = EvolutionManager(trajectory_span_processor=processor, language="cn")
    ttse_mod = TTSEEvolutionModule(
        llm=MagicMock(),
        model="mock-model",
        ttse_config=TTSEConfig(store_path=store_path, evolve_enabled=True, inject_enabled=True),
        success_detector=_RecordingDetector(),
        review_interval=1,
        async_evolution=False,
        language="cn",
    )
    await configure_unified_evolution_runtime(agent, manager=manager, modules=[ttse_mod])
    unified_rail = agent.find_rails_by_type((UnifiedEvolutionRail,))[0]

    session = _DummySession("sess-defer-work")
    invoke_ctx = AgentCallbackContext(
        agent=agent,
        session=session,
        inputs=InvokeInputs(conversation_id="sess-defer-work", query="检查 CRM CSV 分隔符"),
    )
    await unified_rail.before_invoke(invoke_ctx)
    _emit_tool_call_llm_span(
        processor,
        session_id="sess-defer-work",
        user_text="检查 CRM CSV 分隔符",
        tool_name="read_file",
        span_id=0x1011,
    )
    await unified_rail.after_model_call(
        AgentCallbackContext(agent=agent, session=session, inputs=ModelCallInputs())
    )

    _, commit_tool = agent.ability_manager.items[TTSE_COMMIT_TOOL_NAME]
    raw_receipt = await commit_tool.invoke(
        {},
        _tool_callback_context=AgentCallbackContext(agent=agent, session=session),
    )
    receipt = json.loads(raw_receipt)
    assert receipt == {"success": True, "status": "scheduled"}
    assert seen_detects == []

    # Final assistant reply arrives before turn completion.
    _emit_llm_span(
        processor,
        session_id="sess-defer-work",
        user_text="检查 CRM CSV 分隔符",
        assistant_text="已完成检查，CRM CSV 使用分号分隔。",
    )
    await unified_rail.after_model_call(
        AgentCallbackContext(agent=agent, session=session, inputs=ModelCallInputs())
    )
    await unified_rail._on_after_task_iteration(
        AgentCallbackContext(agent=agent, session=session, inputs=SimpleNamespace(result={"output": "Done."})),
        trajectory=None,
    )

    assert len(seen_detects) == 1
    assert seen_detects[0]["query"] == "检查 CRM CSV 分隔符"
    assert seen_detects[0]["reply"] == "已完成检查，CRM CSV 使用分号分隔。"
    assert seen_detects[0]["commit_reason"] == "deferred_commit"
    assert "CRM CSV uses semicolon delimiter" in ttse_mod.ttse_store.facts_texts()
    assert agent._loop_controller.follow_ups == []

    await unified_rail.after_invoke(invoke_ctx)
    await manager.aclose()


@pytest.mark.asyncio
async def test_ttse_followup_commit_reuses_cached_completed_main_turn_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """5-turn unified self-check follow-up commit reuses the cached completed main-turn snapshot."""
    from openjiuwen.agent_evolving.ttse.trajectory_adapter import extract_final_reply
    from openjiuwen.harness.rails.evolution import UNIFIED_EVOLUTION_FOLLOW_UP_TAG

    processor = TrajectorySpanProcessor()
    agent = _DummyAgent(language="cn")
    store_path = str(tmp_path / "bank_followup_cache.json")
    seen_detects: list[dict[str, object]] = []

    class _RecordingDetector(SuccessDetector):
        async def detect(self, trajectory, messages, *, ctx=None, snapshot=None) -> SuccessOutcome:
            del trajectory, ctx
            seen_detects.append(
                {
                    "reply": extract_final_reply(messages),
                    "query": (snapshot or {}).get("ttse_task_query"),
                }
            )
            return SuccessOutcome(outcome="success", score=1.0, reason="recorded")

    async def _fake_induce(**kwargs):
        return (["CRM export header is id;name;city"], [])

    async def _fake_classify(**kwargs):
        return {text: "environment" for text, _ in kwargs["items"]}

    monkeypatch.setattr(ttse_module_impl, "induce", _fake_induce)
    monkeypatch.setattr(ttse_module_impl, "classify_rules", _fake_classify)

    manager = EvolutionManager(trajectory_span_processor=processor, language="cn")
    ttse_mod = TTSEEvolutionModule(
        llm=MagicMock(),
        model="mock-model",
        ttse_config=TTSEConfig(store_path=store_path, evolve_enabled=True, inject_enabled=True),
        success_detector=_RecordingDetector(),
        review_interval=5,
        async_evolution=False,
        language="cn",
    )
    await configure_unified_evolution_runtime(agent, manager=manager, modules=[ttse_mod])
    unified_rail = agent.find_rails_by_type((UnifiedEvolutionRail,))[0]

    session = _DummySession("sess-followup-work")
    main_ctx = AgentCallbackContext(
        agent=agent,
        session=session,
        inputs=InvokeInputs(conversation_id="sess-followup-work", query="检查导出 CSV 表头"),
    )
    await unified_rail.before_invoke(main_ctx)
    _emit_llm_span(
        processor,
        session_id="sess-followup-work",
        user_text="检查导出 CSV 表头",
        assistant_text="表头固定为 id;name;city。",
    )
    await unified_rail.after_model_call(
        AgentCallbackContext(agent=agent, session=session, inputs=ModelCallInputs())
    )
    await unified_rail._on_after_task_iteration(
        AgentCallbackContext(agent=agent, session=session, inputs=SimpleNamespace(result={"output": "Done."})),
        trajectory=None,
    )
    await unified_rail.after_invoke(main_ctx)
    assert seen_detects == []

    # Follow-up round runs and commits using cached main-turn snapshot.
    followup_query = f"<{UNIFIED_EVOLUTION_FOLLOW_UP_TAG}>\ncheck\n</{UNIFIED_EVOLUTION_FOLLOW_UP_TAG}>"
    followup_ctx = AgentCallbackContext(
        agent=agent,
        session=session,
        inputs=InvokeInputs(conversation_id="sess-followup-work", query=followup_query),
    )
    await unified_rail.before_invoke(followup_ctx)
    _emit_tool_call_llm_span(
        processor,
        session_id="sess-followup-work",
        user_text=followup_query,
        tool_name=TTSE_COMMIT_TOOL_NAME,
        span_id=0x1022,
    )
    await unified_rail.after_model_call(
        AgentCallbackContext(agent=agent, session=session, inputs=ModelCallInputs())
    )

    _, commit_tool = agent.ability_manager.items[TTSE_COMMIT_TOOL_NAME]
    raw_receipt = await commit_tool.invoke(
        {},
        _tool_callback_context=AgentCallbackContext(agent=agent, session=session),
    )
    receipt = json.loads(raw_receipt)
    assert receipt == {"success": True, "status": "completed"}
    assert len(seen_detects) == 1
    assert seen_detects[0]["query"] == "检查导出 CSV 表头"
    assert seen_detects[0]["reply"] == "表头固定为 id;name;city。"

    await unified_rail.after_invoke(followup_ctx)
    await manager.aclose()



