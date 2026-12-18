# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for SkillEvolutionModule and SkillCreateModule under EvolutionManager."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from openjiuwen.agent_evolving.trajectory.processor import TrajectorySpanProcessor
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.single_agent.rail.base import (
    AgentCallbackContext,
    InvokeInputs,
    ToolCallInputs,
)
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.harness.prompts.builder import PromptMode, SystemPromptBuilder
from openjiuwen.harness.prompts.sections import SectionName
from openjiuwen.harness.rails.evolution import (
    EVOLUTION_REVIEW_AGENT_NAME,
    EvolutionManager,
    ExplicitTriggerRequest,
    SKILL_CREATE_MODULE_ID,
    SKILL_EVOLUTION_MODULE_ID,
    SkillCreateModule,
    SkillEvolutionModule,
    UnifiedEvolutionRail,
    configure_unified_evolution_runtime,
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


class _DummyLoopController:
    def __init__(self) -> None:
        self.follow_ups: list[str] = []

    def enqueue_follow_up(self, msg: str) -> None:
        self.follow_ups.append(msg)


class _DummyAgent:
    def __init__(self, *, language: str = "cn") -> None:
        self.card = AgentCard(id="agent-skill-test", name="main")
        self.ability_manager = _DummyAbilityManager()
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
    def __init__(self, session_id: str = "sess-skill") -> None:
        self._session_id = session_id
        self._state: dict[str, object] = {}

    def get_session_id(self) -> str:
        return self._session_id

    def get_agent_id(self) -> str:
        return "agent-skill-test"

    def get_state(self, key: str):
        return self._state.get(key)

    def update_state(self, data: dict[str, object]) -> None:
        self._state.update(data)


def _create_skill_dir(tmp_path: Path, skill_name: str = "demo-skill") -> Path:
    skill_dir = tmp_path / skill_name
    evo_dir = skill_dir / "evolution"
    evo_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: demo-skill\ndescription: demo\n---\n\n"
        "# Demo Skill\n\n"
        "## Evolution Index\n- [Rule](evolution/instructions.md#ev_12345678)\n",
        encoding="utf-8",
    )
    (evo_dir / "instructions.md").write_text(
        "### [ev_12345678] Always validate inputs\nCheck inputs first.\n",
        encoding="utf-8",
    )
    return tmp_path


@pytest.mark.asyncio
async def test_skill_evolution_and_create_modules_coexist_with_single_routing_and_interrupts(tmp_path: Path):
    skills_root = _create_skill_dir(tmp_path)
    processor = TrajectorySpanProcessor()
    agent = _DummyAgent(language="cn")
    llm = MagicMock()

    manager = EvolutionManager(trajectory_span_processor=processor, language="cn", auto_save=False)
    skill_evo = SkillEvolutionModule(
        str(skills_root),
        llm=llm,
        model="mock-model",
        auto_save=False,
        language="cn",
        review_interval=2,
    )
    skill_create = SkillCreateModule(str(skills_root), language="cn", auto_trigger=True)

    await configure_unified_evolution_runtime(
        agent,
        manager=manager,
        modules=[skill_evo, skill_create],
    )

    # Tools, subagent, and dynamic interrupt specs are all bound.
    assert "prepare_skill_evolution" in agent.ability_manager.items
    assert "evolve_review_task" in agent.ability_manager.items
    assert "evolve_skill_experiences" in agent.ability_manager.items
    assert [cfg.agent_card.name for cfg in agent.deep_config.subagents] == [EVOLUTION_REVIEW_AGENT_NAME]
    assert "evolve_skill_experiences" in manager.interrupt_rail.get_tools()
    assert "simplify_skill_experiences" in manager.interrupt_rail.get_tools()

    # Unified standing routing prompt lists both modules cleanly in one section.
    unified_rail = agent.find_rails_by_type((UnifiedEvolutionRail,))[0]
    session = _DummySession()
    await unified_rail.before_model_call(AgentCallbackContext(agent=agent, session=session, inputs=SimpleNamespace()))
    section = agent.system_prompt_builder.get_section(SectionName.UNIFIED_EVOLUTION_ROUTING)
    assert section is not None
    rendered = section.render("cn")
    assert f"[{SKILL_EVOLUTION_MODULE_ID}]" in rendered
    assert f"[{SKILL_CREATE_MODULE_ID}]" in rendered

    # Explicit trigger builds /evolve prompt via public API.
    explicit = await manager.trigger_explicit(
        SKILL_EVOLUTION_MODULE_ID,
        ExplicitTriggerRequest(
            action="evolve",
            session_id="sess-skill",
            payload={"skill_name": "demo-skill", "user_intent": "always check schema"},
        ),
    )
    assert explicit.accepted is True
    assert "demo-skill" in explicit.data["followup_prompt"]

    await manager.aclose()


@pytest.mark.asyncio
async def test_skill_evolution_module_preserves_experience_presentation_tracking(tmp_path: Path):
    skills_root = _create_skill_dir(tmp_path)
    processor = TrajectorySpanProcessor()
    agent = _DummyAgent(language="cn")
    manager = EvolutionManager(trajectory_span_processor=processor, language="cn")
    skill_evo = SkillEvolutionModule(
        str(skills_root),
        llm=MagicMock(),
        model="mock-model",
        eval_interval=1,
        language="cn",
    )
    skill_evo.experience_tracker.record_presented_records = AsyncMock()
    await configure_unified_evolution_runtime(agent, manager=manager, modules=[skill_evo])

    unified_rail = agent.find_rails_by_type((UnifiedEvolutionRail,))[0]
    session = _DummySession("sess-track")
    invoke_ctx = AgentCallbackContext(
        agent=agent,
        session=session,
        inputs=InvokeInputs(conversation_id="sess-track", query="run demo"),
    )
    await unified_rail.before_invoke(invoke_ctx)

    tool_inputs = ToolCallInputs(
        tool_name="skill_tool",
        tool_args={"skill_name": "demo-skill", "relative_file_path": "SKILL.md"},
        tool_result=SimpleNamespace(
            data={"skill_content": "See evolution/instructions.md#ev_12345678 for details."}
        ),
        tool_call=ToolCall(id="tc_1", type="function", name="skill_tool", arguments="{}"),
    )
    await unified_rail._on_after_tool_call(
        AgentCallbackContext(agent=agent, session=session, inputs=tool_inputs),
        trajectory=None,
    )

    skill_evo.experience_tracker.record_presented_records.assert_awaited_once()
    call_kwargs = skill_evo.experience_tracker.record_presented_records.await_args.kwargs
    assert call_kwargs["skill_name"] == "demo-skill"
    assert call_kwargs["record_ids"] == ["ev_12345678"]

    await unified_rail.after_invoke(invoke_ctx)
    await manager.aclose()


def test_skill_modules_reply_detection():
    evo = SkillEvolutionModule("/tmp/nonexistent", llm=MagicMock(), model="m")
    create = SkillCreateModule("/tmp/nonexistent")

    assert evo.has_proposed_in_reply("任务完成。是否需要针对该 Skill 发起演进？") is True
    assert evo.has_proposed_in_reply("任务已完成。") is False

    assert create.has_proposed_in_reply("任务完成。是否要将该方法创建为新的 Skill？") is True
    assert create.has_proposed_in_reply("任务已完成。") is False


@pytest.mark.asyncio
async def test_skill_create_watermark_advances_on_blocked_turns_and_preserves_on_other_module_skip(
    tmp_path: Path,
    monkeypatch,
):
    from openjiuwen.agent_evolving.signal.skill_creation import (
        SKILL_CREATION_SIGNAL_PROMPT_ELIGIBLE,
        SkillCreationSignal,
        SkillCreationWindowMetrics,
    )
    from openjiuwen.harness.rails.evolution.manager.trigger_gate import UnifiedTriggerGate
    from openjiuwen.harness.rails.evolution.manager.types import TurnSignalSummary

    create = SkillCreateModule(str(tmp_path), language="cn", auto_trigger=True)
    fake_metrics = SkillCreationWindowMetrics(
        total_raw_tool_calls=7,
        total_effective_tool_calling_iterations=3,
        total_effective_tool_calls=5,
        window_effective_tool_calling_iterations=3,
        window_effective_tool_calls=5,
        skill_tool_used_in_window=False,
    )
    monkeypatch.setattr(create._signal_detector, "collect_metrics", lambda traj, raw_tool_call_watermark=0: fake_metrics)
    monkeypatch.setattr(
        create._signal_detector,
        "detect",
        lambda traj, raw_tool_call_watermark=0, prompted_snapshot=None, metrics=None: [
            SkillCreationSignal(
                signal_type=SKILL_CREATION_SIGNAL_PROMPT_ELIGIBLE,
                reason="threshold",
                metrics=fake_metrics,
            )
        ],
    )

    gate = UnifiedTriggerGate()
    dummy_traj = object()

    # 1) Blocked non-user turn (cron) must still advance raw_tool_call_watermark.
    cron_summary = TurnSignalSummary(
        session_id="s-wm",
        scope_key=("agent", "s-wm", ""),
        turn_index=0,
        turns_since_last_check=0,
        is_follow_up=False,
        run_kind="cron",
        invoke_tool_calls=2,
        has_execution_failure=False,
        session_trajectory=dummy_traj,  # type: ignore[arg-type]
    )
    decision_cron = gate.evaluate(cron_summary, [create])
    assert not decision_cron.should_trigger
    assert create._last_followed_tool_call_counts["s-wm"] == 7

    # 2) When another module silently dispatched in-turn, SkillCreateModule's prompted totals must NOT be consumed.
    silent_other_summary = TurnSignalSummary(
        session_id="s-wm",
        scope_key=("agent", "s-wm", ""),
        turn_index=1,
        turns_since_last_check=1,
        is_follow_up=False,
        run_kind="",
        invoke_tool_calls=5,
        has_execution_failure=False,
        silent_dispatched_modules=frozenset({"ttse"}),
        session_trajectory=dummy_traj,  # type: ignore[arg-type]
    )
    decision_other = gate.evaluate(silent_other_summary, [create])
    assert decision_other.skipped_reason == "already_silent_dispatched"
    assert "s-wm" not in create._last_prompted_tool_totals


@pytest.mark.asyncio
async def test_skill_evolution_sys_operation_skills_dir_disabled_regular_and_counter_reset(tmp_path: Path):
    skills_a = _create_skill_dir(tmp_path / "dir_a", "skill-a")
    skills_b = _create_skill_dir(tmp_path / "dir_b", "skill-b")
    processor = TrajectorySpanProcessor()
    agent = _DummyAgent(language="cn")
    manager = EvolutionManager(trajectory_span_processor=processor, language="cn")
    skill_evo = SkillEvolutionModule(
        str(skills_a),
        llm=MagicMock(),
        model="mock-model",
        disabled_skills=["skill-disabled"],
        review_interval=5,
    )
    await configure_unified_evolution_runtime(agent, manager=manager, modules=[skill_evo])
    unified_rail = agent.find_rails_by_type((UnifiedEvolutionRail,))[0]

    # P0-5: set_sys_operation propagates into EvolutionStore.
    fake_sys_op = object()
    unified_rail.set_sys_operation(fake_sys_op)
    assert skill_evo.evolution_store.sys_operation is fake_sys_op

    # P0-5: skills_dir hot update preserves sys_operation and refreshes store.
    manager.update_module_config(SKILL_EVOLUTION_MODULE_ID, {"skills_dir": str(skills_b)})
    assert skill_evo.evolution_store.sys_operation is fake_sys_op
    assert "skill-b" in skill_evo.evolution_store.list_skill_names()

    # P0-5: disabled skill returns empty prompt; non-regular team-skill filtered out.
    disabled_res = await skill_evo.request_user_evolution("skill-disabled", "update")
    assert disabled_res.followup_prompt is None
    skill_evo._subject_payload = lambda name: {"kind": "team-skill", "name": name}  # type: ignore[method-assign]
    team_res = await skill_evo.request_user_evolution("team-only", "update")
    assert team_res.followup_prompt is None

    # P0-5: missing evolve_review_task raises explicit RuntimeError.
    agent.ability_manager.remove_ability("evolve_review_task")
    with pytest.raises(RuntimeError, match="evolve_review_task"):
        await skill_evo.request_user_evolution("skill-b", "update")

    # P0-4: notify_check_completed resets module's periodic review counter.
    skill_evo._review_turns_by_session["sess-cnt"] = 4
    manager.notify_check_completed("sess-cnt", turn_index=3, triggered_fallback=False)
    assert skill_evo._review_turns_by_session["sess-cnt"] == 0

    await manager.aclose()


def test_manager_package_has_zero_imports_from_legacy_business_rails():
    """Guardrail: ensure the new unified evolution manager never imports legacy business rails."""
    import ast
    import openjiuwen.harness.rails.evolution.manager as manager_pkg

    forbidden_modules = {
        "skill_evolution_rail",
        "skill_create_rail",
        "ttse_rail",
        "team_skill_evolution_rail",
        "team_skill_create_rail",
        "member_skill_evolution_rail",
        "team_member_skill_evolution_rail",
    }
    manager_root = Path(manager_pkg.__file__).resolve().parent
    violations: list[str] = []
    for py_file in sorted(manager_root.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                parts = set(node.module.split("."))
                hit = parts & forbidden_modules
                if hit:
                    violations.append(f"{py_file.name}:{node.lineno} imports {node.module}")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    parts = set(alias.name.split("."))
                    hit = parts & forbidden_modules
                    if hit:
                        violations.append(f"{py_file.name}:{node.lineno} imports {alias.name}")
    assert violations == []


def test_skill_evolution_module_build_evaluation_snippet_self_contained():
    messages = [
        {"role": "user", "content": "older unrelated turn"},
        {
            "role": "assistant",
            "content": "loading skill",
            "tool_calls": [
                {
                    "name": "skill_tool",
                    "arguments": '{"skill_name": "deploy-helper", "relative_file_path": "skill"}',
                }
            ],
        },
        {"role": "tool", "content": "# Deploy Helper"},
        {"role": "assistant", "content": "Deployment finished with [已复核]."},
    ]
    snippet = SkillEvolutionModule._build_evaluation_snippet(messages, "deploy-helper")
    assert "older unrelated turn" not in snippet
    assert "loading skill" in snippet
    assert "Deployment finished with [已复核]." in snippet


