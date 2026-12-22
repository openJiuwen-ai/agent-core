# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SkillEvolutionModule: Skill evolution capability adapted to EvolutionModule protocol."""

from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
import json
from pathlib import Path
import posixpath
import re
from typing import Any, Mapping, Sequence, Union
import weakref

from openjiuwen.agent_evolving.checkpointing import EvolutionStore
from openjiuwen.agent_evolving.experience import ExperienceTracker
from openjiuwen.agent_evolving.experience.draft_schema import normalize_subject
from openjiuwen.agent_evolving.experience.scorer import (
    EVALUATE_LLM_POLICY,
    SIMPLIFY_LLM_POLICY,
    ExperienceScorer,
)
from openjiuwen.agent_evolving.experience.skill_experience_manager import ExperienceManager
from openjiuwen.agent_evolving.optimizer.llm_resilience import LLMInvokePolicy
from openjiuwen.agent_evolving.tools import create_main_evolution_tools
from openjiuwen.agent_evolving.trajectory.messages import (
    DEFAULT_EVOLUTION_MESSAGE_FIELDS,
    tool_call_arguments,
    tool_call_name,
    trajectory_to_messages,
)
from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.llm.model import Model
from openjiuwen.core.session import InteractiveInput
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, ToolCallInputs
from openjiuwen.harness.rails.evolution.commands import (
    build_evolve_review_command_prompt,
    build_simplify_command_prompt,
)
from openjiuwen.harness.rails.evolution.contracts import (
    EvolutionRequestResult,
    SimplifyRequestResult,
)
from openjiuwen.harness.rails.evolution.evolution_interrupt_rail import (
    EvolutionInterruptRail,
    EvolutionInterruptSpec,
)
from openjiuwen.harness.rails.evolution.manager.module import EvolutionModule
from openjiuwen.harness.rails.evolution.manager.types import (
    ExplicitTriggerRequest,
    ExplicitTriggerResult,
    InteractionMode,
    MaintenanceContext,
    ModuleBindingContext,
    ModuleRoutingProfile,
    ModuleTriggerSignal,
    ToolRegistration,
    TrajectoryViewKind,
    TurnSignalSummary,
)
from openjiuwen.harness.rails.evolution.review.runtime import EvolutionReviewRuntime
from openjiuwen.harness.rails.evolution.review.subagent import (
    EVOLUTION_REVIEW_AGENT_NAME,
    build_evolution_review_agent_config,
)
from openjiuwen.harness.schema.config import SubAgentConfig

SKILL_EVOLUTION_MODULE_ID = "skill_evolution"
_NON_REGULAR_SKILL_KINDS = frozenset({"team-skill", "swarm-skill"})
_EVAL_SNIPPET_MAX_MESSAGES = 20
_EVAL_SNIPPET_POST_PRESENT_MAX_CHARS = 800

_ACTIVE_EVOLUTION_TOOL_NAMES = frozenset(
    {
        "prepare_skill_evolution",
        "evolve_review_task",
        "evolve_skill_experiences",
        "simplify_skill_experiences",
    }
)
_PROPOSAL_INQUIRY_CUES = (
    "?",
    "？",
    "是否",
    "要不要",
    "需要我",
    "希望我",
    "要我",
    "可以帮你",
    "建议",
    "确认",
    "would you like",
    "should i",
    "do you want",
    "want me to",
    "shall i",
)
_DEFINITIONAL_EXCLUSION_CUES = ("什么是", "what is ", "what are ")


def _extract_proposal_tail_sentences(text: str) -> list[str]:
    lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    if not lines:
        return []
    tail = "\n".join(lines[-3:])[-360:]
    return [seg.strip() for seg in re.split(r"[。\n!！]+", tail) if seg.strip()]


def _is_interactive_input_resume(raw_query: Any) -> bool:
    if isinstance(raw_query, InteractiveInput):
        return True
    if isinstance(raw_query, str):
        stripped = raw_query.strip()
        return stripped.startswith("user_inputs=") and (
            "raw_inputs=" in stripped or "interrupt_answers=" in stripped
        )
    return False


def _extract_tool_args(tool_args: Any) -> dict[str, Any]:
    """Return tool args as a dict, accepting JSON-encoded tool calls."""
    if isinstance(tool_args, dict):
        return tool_args
    if isinstance(tool_args, str):
        try:
            parsed = json.loads(tool_args)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def _extract_tool_content(inputs: ToolCallInputs) -> str:
    """Extract textual content from common tool result shapes."""
    result = inputs.tool_result
    data = getattr(result, "data", None)
    if isinstance(data, dict):
        content = data.get("skill_content") or data.get("content") or ""
        if content:
            return content if isinstance(content, str) else str(content)

    tool_msg = inputs.tool_msg
    if tool_msg is not None and hasattr(tool_msg, "content"):
        content = tool_msg.content
        return content if isinstance(content, str) else str(content)

    content = getattr(result, "content", "")
    return content if isinstance(content, str) else str(content)


_EVOLUTION_PROPOSAL_ACTION_TERMS = (
    "演进",
    "演化",
    "沉淀经验",
    "沉淀到",
    "写入该技能",
    "写入技能",
    "写入 skill",
    "写入该 skill",
    "固化为",
    "固化到",
    "长期约束",
    "更新 skill",
    "更新该 skill",
    "更新技能",
    "更新该技能",
    "记录到技能",
    "记录到该技能",
    "evolve",
    "evolution",
    "update the skill",
    "update skill",
    "save to the skill",
    "add to the skill",
    "persist to the skill",
)
_EVOLUTION_PROPOSAL_SKILL_TERMS = ("skill", "技能")
_SKILL_MD_RE = re.compile(r"[/\\]([^/\\]+)[/\\]SKILL\.md", re.IGNORECASE)
_SKILL_READ_TOOLS = frozenset({"read", "read_file", "read_file_stream"})
_EXPERIENCE_RECORD_HEADING_RE = re.compile(r"#+\s*\[([A-Za-z0-9_-]+)\]")
_EXPERIENCE_INDEX_ID_RE = re.compile(r"(?:#|/)(ev_[A-Za-z0-9_-]+)\b")


def _normalize_disabled_skills(raw: Union[str, list[str], None]) -> set[str]:
    if raw is None:
        return set()
    if isinstance(raw, str):
        text = raw.strip()
        return {text} if text else set()
    return {str(item).strip() for item in raw if str(item).strip()}


def _normalize_skill_relative_file_path(relative_file_path: str) -> str:
    """Canonical relative path for the primary skill entry file (``SKILL.md``)."""
    raw = (relative_file_path or "").strip()
    if not raw:
        return "SKILL.md"
    normalized = raw.replace("\\", "/").removeprefix("./")
    if "/" in normalized:
        prefix, base = normalized.rsplit("/", 1)
    else:
        prefix, base = "", normalized
    if "." not in base and base.casefold() == "skill":
        return f"{prefix}/SKILL.md" if prefix else "SKILL.md"
    return raw


class SkillEvolutionModule(EvolutionModule):
    """Unified EvolutionModule for updating and maintaining existing Agent Skills.

    Preserves the full active-review workflow (``prepare_skill_evolution``,
    ``evolve_review_task``, ``evolve_skill_experiences``, ``evolution_reviewer``
    subagent, dynamic ``EvolutionInterruptSpec`` approval rules) as well as
    ``after_tool_call`` experience presentation tracking and periodic scoring.
    """

    def __init__(
        self,
        skills_dir: Union[str, list[str]],
        *,
        llm: Model,
        model: str,
        review_runtime: EvolutionReviewRuntime | None = None,
        auto_save: bool = False,
        language: str = "cn",
        disabled_skills: Union[str, list[str], None] = None,
        eval_interval: int = 5,
        review_interval: int = 5,
        signal_trigger: bool = False,
        review_agent_max_iterations: int = 25,
        evaluate_llm_policy: LLMInvokePolicy = EVALUATE_LLM_POLICY,
        simplify_llm_policy: LLMInvokePolicy = SIMPLIFY_LLM_POLICY,
        interaction_mode: InteractionMode = InteractionMode.ASK_BEFORE_RUN,
        enabled: bool = True,
    ) -> None:
        if eval_interval < 1:
            raise ValueError("eval_interval must be >= 1")
        if review_interval < 1:
            raise ValueError("review_interval must be >= 1")
        if review_agent_max_iterations < 1:
            raise ValueError("review_agent_max_iterations must be >= 1")

        self._skills_dir = skills_dir
        self._llm = llm
        self._model = model
        self._language = str(language or "cn")
        self._auto_save = bool(auto_save)
        self._disabled_skills = _normalize_disabled_skills(disabled_skills)
        self._eval_interval = eval_interval
        self._review_interval = review_interval
        self._signal_trigger = bool(signal_trigger)
        self._review_agent_max_iterations = review_agent_max_iterations
        self._interaction_mode = interaction_mode
        self._enabled = bool(enabled)

        self._evolution_store = EvolutionStore(skills_dir)
        self._review_runtime = review_runtime or EvolutionReviewRuntime()
        self._scorer = ExperienceScorer(
            llm,
            model,
            self._language,
            evaluate_llm_policy=evaluate_llm_policy,
            simplify_llm_policy=simplify_llm_policy,
        )
        self._skill_ops: dict[str, Any] = {}
        self._pending_approval_snapshots: dict[str, Any] = {}
        self._pending_governance: dict[str, dict[str, Any]] = {}
        self._experience_manager = ExperienceManager(
            store=self._evolution_store,
            scorer=self._scorer,
            language=self._language,
            skill_ops=self._skill_ops,
            pending_approval_snapshots=self._pending_approval_snapshots,
            pending_governance=self._pending_governance,
            subject_kind="skill",
        )
        self._experience_tracker = ExperienceTracker(
            store=self._evolution_store,
            scorer=self._scorer,
            eval_interval=self._eval_interval,
        )
        self._manager: Any | None = None
        self._agent: Any | None = None
        self._max_tracked_sessions: int = 256
        self._last_session_ref: OrderedDict[str, Any] = OrderedDict()
        self._review_turns_by_session: OrderedDict[str, int] = OrderedDict()
        self._active_evolution_by_session: OrderedDict[str, bool] = OrderedDict()

    def _set_active_evolution(self, session_id: str, active: bool) -> None:
        key = session_id or "__default__"
        self._active_evolution_by_session[key] = active
        self._active_evolution_by_session.move_to_end(key)
        while len(self._active_evolution_by_session) > self._max_tracked_sessions:
            self._active_evolution_by_session.popitem(last=False)

    @staticmethod
    def _resolve_session_id(ctx: AgentCallbackContext | None) -> str:
        if ctx is None:
            return ""
        session = getattr(ctx, "session", None)
        if session is not None:
            getter = getattr(session, "get_session_id", None)
            if callable(getter):
                sid = getter()
                if sid:
                    return str(sid)
            sid = getattr(session, "session_id", None)
            if callable(sid):
                sid = sid()
            if sid:
                return str(sid)
        inputs = getattr(ctx, "inputs", None)
        cid = getattr(inputs, "conversation_id", None)
        return str(cid or "")

    def _store_session_ref(self, session_id: str, session: Any) -> None:
        if not session_id or session is None:
            return
        try:
            ref: Any = weakref.ref(session)
        except TypeError:
            ref = session
        self._last_session_ref[session_id] = ref
        self._last_session_ref.move_to_end(session_id)
        while len(self._last_session_ref) > self._max_tracked_sessions:
            self._last_session_ref.popitem(last=False)

    def _get_session_ref(self, session_id: str) -> Any | None:
        stored = self._last_session_ref.get(session_id)
        if stored is None:
            return None
        if isinstance(stored, weakref.ReferenceType):
            resolved = stored()
            if resolved is None:
                self._last_session_ref.pop(session_id, None)
            return resolved
        return stored

    def _set_review_turns(self, session_id: str, count: int) -> None:
        self._review_turns_by_session[session_id] = count
        self._review_turns_by_session.move_to_end(session_id)
        while len(self._review_turns_by_session) > self._max_tracked_sessions:
            self._review_turns_by_session.popitem(last=False)

    # ---- Protocol identity & properties ----

    @property
    def module_id(self) -> str:
        return SKILL_EVOLUTION_MODULE_ID

    @property
    def interaction_mode(self) -> InteractionMode:
        return self._interaction_mode

    @property
    def required_trajectory_view(self) -> TrajectoryViewKind:
        return TrajectoryViewKind.SESSION_WINDOW

    @property
    def enabled(self) -> bool:
        return self._enabled

    @enabled.setter
    def enabled(self, value: bool) -> None:
        self._enabled = bool(value)

    @property
    def auto_save(self) -> bool:
        return self._auto_save

    @property
    def evolution_store(self) -> EvolutionStore:
        return self._evolution_store

    @property
    def review_runtime(self) -> EvolutionReviewRuntime:
        return self._review_runtime

    @property
    def experience_manager(self) -> ExperienceManager:
        return self._experience_manager

    @property
    def experience_tracker(self) -> ExperienceTracker:
        return self._experience_tracker

    @property
    def approval_submission_service(self) -> Any:
        return self._experience_manager.experience_submission_service

    # ---- Routing profile ----

    def get_routing_profile(self, language: str = "cn") -> ModuleRoutingProfile:
        if str(language or self._language).lower().startswith("en"):
            return ModuleRoutingProfile(
                module_id=self.module_id,
                display_name="Skill Evolution",
                interaction_mode=self._interaction_mode,
                scope_summary=(
                    "Update only an existing Skill used by or clearly attributable to this task with reusable "
                    "workflows, confirmation gates, standards, constraints, or troubleshooting paths. Never "
                    "recast a new-Skill creation need as evolution."
                ),
                when_to_trigger=(
                    "High-priority user intent: the user explicitly corrects or defines a future workflow, "
                    'gate, standard, tool-use practice, or troubleshooting method (e.g. "check yyy first for '
                    'future xxx" or "use this standard for later xxx"; do not keyword-match mechanically), '
                    "without requiring a complex trace; OR a used Skill exposes a reusable missing step, "
                    "precheck, validation, fallback, outdated content, edge case, or failure path."
                ),
                when_to_skip=(
                    "No existing Skill was used or is clearly attributable; a brand-new Skill is needed; "
                    "only one-off session/PR/task parameters or a transient permission/network/environment "
                    "failure occurred without exposing a missing precheck/fallback; or the Skill/experience "
                    "already covers the rule."
                ),
                action_instruction=(
                    "Append 1-2 concise sentences at the end of your normal reply stating both the concrete "
                    "reusable update and a direct question asking whether to start Skill evolution; only invoke "
                    "prepare_skill_evolution / evolve_review_task / evolve_skill_experiences after explicit "
                    "user confirmation (never use interactive confirmation; refusal ends it; ambiguity gets a "
                    "minimal plain-text clarification)."
                ),
                priority=10,
            )
        return ModuleRoutingProfile(
            module_id=self.module_id,
            display_name="技能演进",
            interaction_mode=self._interaction_mode,
            scope_summary=(
                "只更新本轮使用或可明确归因的既有 Skill，沉淀未来可复用的流程、确认门禁、质量标准、"
                "工具使用或排障路径；不创建新 Skill，不把创建需求改写成演进。"
            ),
            when_to_trigger=(
                "高优先级用户意图：用户明确纠正或规定以后同类任务的流程、门禁、标准、工具用法或排障方式"
                "（等价语义如“以后做 xxx 都先检查 yyy”或“后续 xxx 都按这个判断标准”，勿机械匹配关键词），"
                "确认目标 Skill 归属且未覆盖后优先建议，不要求复杂轨迹；或已用 Skill 暴露可复用的缺步骤、"
                "前置检查、验证、fallback、过时内容、边界条件或失败路径。"
            ),
            when_to_skip=(
                "未使用且无法归因到既有 Skill；属于新建 Skill 需求；仅涉及当前 session/PR/一次性参数；"
                "单次权限/网络/环境/第三方故障未暴露缺失前置条件或排障路径；或已有 Skill/经验已清晰覆盖。"
            ),
            action_instruction=(
                "仅在普通最终回复末尾追加 1~2 句，同时包含具体可复用更新点与是否发起 Skill 演进的明确问题；"
                "仅在上一条回复明确询问且用户肯定确认后，调用 prepare_skill_evolution / evolve_review_task / "
                "evolve_skill_experiences（拒绝则结束，含糊或冲突用普通文本最小澄清，勿用交互式确认）。"
            ),
            priority=10,
        )

    # ---- Tools, SubAgents & Dynamic Interrupt Specs ----

    def get_tools(self, context: ModuleBindingContext) -> Sequence[ToolRegistration]:
        tools = create_main_evolution_tools(
            query_service=self._experience_manager.experience_query_service,
            submission_service=self._experience_manager.experience_submission_service,
            prepare_scope=self._prepare_evolution_review_scope,
            review_runtime=self._review_runtime,
            language=context.language or self._language,
            agent_id=context.agent_id,
            parent_agent=context.agent,
        )
        return [ToolRegistration(tool=tool, direct_exposure=False, internal_silent=False) for tool in tools]

    def get_subagents(self, context: ModuleBindingContext) -> Sequence[SubAgentConfig]:
        config = build_evolution_review_agent_config(
            runtime=self._review_runtime,
            query_service=self._experience_manager.experience_query_service,
            store=self._evolution_store,
            model=None,
            language=context.language or self._language,
            max_iterations=self._review_agent_max_iterations,
            agent_id=context.agent_id,
        )
        return (config,)

    def get_interrupt_specs(self) -> Sequence[EvolutionInterruptSpec]:
        async def _preflight_evolve(ctx: AgentCallbackContext, args: dict[str, Any]) -> Any:
            submission_service = self._experience_manager.experience_submission_service
            review_runtime = self._review_runtime
            subject = normalize_subject(args.get("subject")).to_payload()
            try:
                resolved = submission_service.prepare_evolve_submission(
                    review_runtime=review_runtime,
                    evolution_review_ref=str(args.get("evolution_review_ref") or ""),
                    subject=subject,
                    selected_proposal_ids=list(args.get("selected_proposal_ids") or []),
                    session_id=EvolutionInterruptRail.resolve_session_id(ctx),
                )
            except KeyError as exc:
                raise ValueError("unknown evolution_review_ref") from exc
            return (subject, resolved)

        async def _preflight_simplify(ctx: AgentCallbackContext, args: dict[str, Any]) -> Any:
            del ctx
            submission_service = self._experience_manager.experience_submission_service
            subject = normalize_subject(args.get("subject")).to_payload()
            await submission_service.prepare_simplify_submission(subject, list(args.get("actions") or []))
            return (subject, None)

        def _render_evolve(args: dict[str, Any], preflight_result: Any, language: str) -> str:
            subject, resolved = preflight_result
            helper = EvolutionInterruptRail(auto_save=self._auto_save, language=language, specs=())
            return helper.render_approval_message(
                operation="evolve",
                args=args,
                subject=subject,
                resolved=resolved,
            )

        def _render_simplify(args: dict[str, Any], preflight_result: Any, language: str) -> str:
            subject, resolved = preflight_result
            helper = EvolutionInterruptRail(auto_save=self._auto_save, language=language, specs=())
            return helper.render_approval_message(
                operation="simplify",
                args=args,
                subject=subject,
                resolved=resolved,
            )

        def _key_for(tool_name: str):
            def _builder(args: dict[str, Any]) -> str:
                subject = normalize_subject(args.get("subject")).to_payload()
                return EvolutionInterruptRail.build_active_auto_confirm_key(tool_name, subject)

            return _builder

        def _error_data(tool_name: str, ctx: AgentCallbackContext) -> dict[str, Any]:
            args = EvolutionInterruptRail.extract_active_tool_args(ctx)
            return {
                "tool_name": tool_name,
                "evolution_review_ref": str(args.get("evolution_review_ref") or ""),
                "selected_proposal_ids": list(args.get("selected_proposal_ids") or []),
            }

        return (
            EvolutionInterruptSpec(
                owner_module_id=self.module_id,
                tool_name="evolve_skill_experiences",
                preflight=_preflight_evolve,
                render_approval_message=_render_evolve,
                auto_confirm_key_fn=_key_for("evolve_skill_experiences"),
                respects_auto_save=True,
                error_data_fn=_error_data,
            ),
            EvolutionInterruptSpec(
                owner_module_id=self.module_id,
                tool_name="simplify_skill_experiences",
                preflight=_preflight_simplify,
                render_approval_message=_render_simplify,
                auto_confirm_key_fn=_key_for("simplify_skill_experiences"),
                respects_auto_save=True,
                error_data_fn=_error_data,
            ),
        )

    # ---- Trigger signal & reply detection ----

    def evaluate_trigger_signal(self, summary: TurnSignalSummary) -> ModuleTriggerSignal:
        if self.has_acted_in_turn(summary):
            return ModuleTriggerSignal(module_id=self.module_id, should_trigger=False)
        if self._signal_trigger:
            active_skills = [s for s in summary.skill_tools_used if s not in self._disabled_skills]
            if active_skills and summary.has_execution_failure:
                return ModuleTriggerSignal(
                    module_id=self.module_id,
                    should_trigger=True,
                    reason="skill_execution_failure",
                    high_priority=True,
                )
        session_id = summary.session_id
        count = self._review_turns_by_session.get(session_id, 0) + 1
        self._set_review_turns(session_id, count)
        if count >= self._review_interval:
            return ModuleTriggerSignal(
                module_id=self.module_id,
                should_trigger=True,
                reason=f"review_interval:{self._review_interval}",
            )
        return ModuleTriggerSignal(module_id=self.module_id, should_trigger=False)

    def on_check_completed(
        self,
        session_id: str,
        *,
        triggered_fallback: bool = False,
    ) -> None:
        """Reset periodic review counter whenever an in-turn or fallback unified check completes."""
        del triggered_fallback
        self._set_review_turns(session_id, 0)

    def has_acted_in_turn(self, summary: TurnSignalSummary) -> bool:
        """Return True when active Skill evolution tools or review scope ran during this invoke."""
        key = summary.session_id or "__default__"
        return bool(self._active_evolution_by_session.get(key, False))

    def has_proposed_in_reply(self, assistant_output: str) -> bool:
        if not assistant_output:
            return False
        for sentence in _extract_proposal_tail_sentences(assistant_output):
            normalized = sentence.lower()
            if any(cue in normalized for cue in _DEFINITIONAL_EXCLUSION_CUES):
                continue
            has_action = any(term in normalized for term in _EVOLUTION_PROPOSAL_ACTION_TERMS)
            has_skill = any(term in normalized for term in _EVOLUTION_PROPOSAL_SKILL_TERMS)
            has_cue = any(cue in normalized for cue in _PROPOSAL_INQUIRY_CUES)
            if has_action and has_skill and has_cue:
                return True
        return False

    # ---- Lifecycle & presentation tracking (Anchor 3) ----

    def on_attach(self, manager: Any, agent: Any) -> None:
        self._manager = manager
        self._agent = agent

    def on_detach(self, manager: Any, agent: Any) -> None:
        del manager
        if self._agent is agent:
            self._agent = None
        self._manager = None
        self._last_session_ref.clear()
        self._active_evolution_by_session.clear()

    async def on_before_invoke(self, ctx: AgentCallbackContext) -> None:
        session = getattr(ctx, "session", None)
        session_id = self._resolve_session_id(ctx)
        if session_id and session is not None:
            self._store_session_ref(session_id, session)
        raw_query = getattr(getattr(ctx, "inputs", None), "query", None)
        if _is_interactive_input_resume(raw_query):
            return
        self._set_active_evolution(session_id, False)

    def evict_session(self, session_id: str) -> None:
        """Drop per-session weak references and counters."""
        if not session_id:
            return
        self._last_session_ref.pop(session_id, None)
        self._review_turns_by_session.pop(session_id, None)
        self._active_evolution_by_session.pop(session_id, None)

    async def aclose(
        self,
        *,
        timeout: float = 30.0,
        grace_timeout: float = 5.0,
    ) -> None:
        del timeout, grace_timeout
        self._last_session_ref.clear()
        self._review_turns_by_session.clear()
        self._active_evolution_by_session.clear()
        self._skill_ops.clear()
        self._pending_approval_snapshots.clear()
        self._pending_governance.clear()
        self._agent = None
        self._manager = None

    async def on_after_tool_call(
        self,
        ctx: AgentCallbackContext,
        *,
        tool_name: str,
        tool_args: Any,
        tool_result: Any,
        trajectory: Any = None,
    ) -> None:
        """Preserve experience presentation tracking from SKILL.md and evolution/*.md reads."""
        del tool_args, tool_result, trajectory
        inputs = ctx.inputs
        if not isinstance(inputs, ToolCallInputs):
            return
        session = getattr(ctx, "session", None)
        session_id = self._resolve_session_id(ctx)
        if session_id and session is not None:
            self._store_session_ref(session_id, session)
        resolved_tool = str(tool_name or getattr(inputs, "tool_name", "") or "").strip()
        if resolved_tool in _ACTIVE_EVOLUTION_TOOL_NAMES:
            self._set_active_evolution(session_id, True)

        content = _extract_tool_content(inputs)
        detail_skill = self._detect_experience_detail_read(inputs)
        if detail_skill:
            if detail_skill in self._disabled_skills:
                return
            record_ids = self._extract_presented_record_ids(content)
            if record_ids:
                await self._experience_tracker.record_presented_records(
                    session=session,
                    skill_name=detail_skill,
                    presentation_snippet="",
                    record_ids=record_ids,
                )
            return

        index_skill = self._detect_skill_index_read(inputs)
        if not index_skill or index_skill in self._disabled_skills:
            return
        record_ids = self._extract_index_record_ids(content)
        if record_ids:
            await self._experience_tracker.record_presented_records(
                session=session,
                skill_name=index_skill,
                presentation_snippet="",
                record_ids=record_ids,
            )

    async def on_maintenance_tick(self, maint_ctx: MaintenanceContext) -> None:
        """Run periodic experience effectiveness scoring when presented entries reach eval_interval."""
        session = maint_ctx.session if maint_ctx.session is not None else self._get_session_ref(maint_ctx.session_id)
        if session is None:
            return
        presented_entries = self._experience_tracker.consume_eval_state(session)
        if not presented_entries:
            return

        session_traj = maint_ctx.summary.session_trajectory
        messages: list[dict[str, Any]] = []
        if session_traj is not None:
            messages = list(
                trajectory_to_messages(
                    session_traj,
                    fields=DEFAULT_EVOLUTION_MESSAGE_FIELDS,
                )
            )
        detached_entries = [deepcopy(entry) for entry in presented_entries]
        detached_messages = [deepcopy(msg) for msg in messages]

        async def _score() -> None:
            await self._experience_tracker.evaluate_presented(
                detached_entries,
                messages=detached_messages,
                build_snippet=self._build_evaluation_snippet,
            )

        if self._manager is not None:
            self._manager.dispatch_silent(
                self.module_id,
                _score,
                task_label="score",
            )
        else:
            await _score()

    # ---- Explicit trigger (/evolve, /evolve_simplify, /evolve_rebuild) ----

    async def on_explicit_trigger(
        self,
        request: ExplicitTriggerRequest,
    ) -> ExplicitTriggerResult:
        action = str(request.action or "evolve").strip().lower()
        skill_name = str(request.payload.get("skill_name") or "").strip()
        user_intent = str(request.payload.get("user_intent") or "").strip()
        if not skill_name:
            return ExplicitTriggerResult(
                accepted=False,
                status="rejected",
                message="skill_name is required for SkillEvolutionModule explicit trigger",
            )

        if action == "evolve":
            result = await self.request_user_evolution(skill_name, user_intent)
            return ExplicitTriggerResult(
                accepted=bool(result.followup_prompt),
                status="accepted" if result.followup_prompt else "skipped",
                data={
                    "skill_name": result.skill_name,
                    "mode": result.mode,
                    "followup_prompt": result.followup_prompt,
                },
            )
        if action == "simplify":
            result = await self.request_simplify(skill_name, user_intent or None)
            return ExplicitTriggerResult(
                accepted=bool(result.followup_prompt),
                status="accepted" if result.followup_prompt else "skipped",
                data={
                    "skill_name": result.skill_name,
                    "mode": result.mode,
                    "followup_prompt": result.followup_prompt,
                },
            )
        if action == "rebuild":
            prompt = await self.request_rebuild(skill_name, user_intent or None)
            return ExplicitTriggerResult(
                accepted=bool(prompt),
                status="accepted" if prompt else "skipped",
                data={
                    "skill_name": skill_name,
                    "followup_prompt": prompt or "",
                },
            )
        return ExplicitTriggerResult(
            accepted=False,
            status="rejected",
            message=f"unsupported action '{action}' for SkillEvolutionModule",
        )

    async def request_user_evolution(
        self,
        skill_name: str,
        user_intent: str = "",
    ) -> EvolutionRequestResult:
        """Build an active-review prompt for `/evolve <skill_name>`."""
        self._ensure_evolve_review_task_available()
        if skill_name in self._disabled_skills:
            return EvolutionRequestResult(skill_name=skill_name)
        subject = self._active_review_subject(skill_name)
        if subject is None:
            return EvolutionRequestResult(skill_name=skill_name)
        prompt = build_evolve_review_command_prompt(
            subject=subject,
            user_intent=user_intent,
            review_agent_name=EVOLUTION_REVIEW_AGENT_NAME,
            language=self._language,
        )
        return EvolutionRequestResult(
            skill_name=skill_name,
            mode="agent_prompt",
            followup_prompt=prompt,
        )

    async def request_simplify(
        self,
        skill_name: str,
        user_intent: str | None = None,
        *,
        max_index_records: int = 100,
    ) -> SimplifyRequestResult:
        """Build a simplify command prompt for `/evolve_simplify <skill_name>`."""
        subject = self._subject_payload(skill_name)
        index = await self._experience_manager.experience_query_service.list_experiences(
            subject,
            min_score=None,
            limit=max_index_records,
            cursor=None,
            target=None,
            section=None,
            query=None,
            sort="score_desc",
        )
        return SimplifyRequestResult(
            skill_name=skill_name,
            mode="agent_prompt",
            followup_prompt=build_simplify_command_prompt(
                subject=subject,
                user_intent=user_intent,
                full_index=index,
                index_complete=not bool(index.get("has_more")),
                language=self._language,
            ),
        )

    async def request_rebuild(
        self,
        skill_name: str,
        user_intent: str | None = None,
        *,
        min_score: float = 0.5,
        max_context_records: int = 40,
        max_context_chars: int = 20000,
    ) -> str | None:
        """Build a rebuild command prompt for `/evolve_rebuild <skill_name>`."""
        return await self._experience_manager.request_rebuild(
            skill_name,
            user_intent=user_intent,
            min_score=min_score,
            max_context_records=max_context_records,
            max_context_chars=max_context_chars,
        )

    # ---- Hot updates ----

    def on_model_update(self, llm: Model, model: str) -> None:
        self._llm = llm
        self._model = model
        self._scorer.update_llm(llm, model)

    def on_language_update(self, language: str) -> None:
        self._language = str(language or "cn")
        update_scorer_lang = getattr(self._scorer, "update_language", None)
        if callable(update_scorer_lang):
            update_scorer_lang(self._language)
        update_mgr_lang = getattr(self._experience_manager, "update_language", None)
        if callable(update_mgr_lang):
            update_mgr_lang(self._language)

    def on_auto_save_update(self, auto_save: bool) -> None:
        self._auto_save = bool(auto_save)

    def on_sys_operation_update(self, sys_operation: Any) -> None:
        self._evolution_store.sys_operation = sys_operation

    def on_config_update(self, config: Mapping[str, Any]) -> None:
        if "skills_dir" in config and config["skills_dir"] is not None:
            new_skills_dir = config["skills_dir"]
            if new_skills_dir != self._skills_dir:
                self._skills_dir = new_skills_dir
                prev_sys_op = getattr(self._evolution_store, "sys_operation", None)
                self._evolution_store = EvolutionStore(new_skills_dir)
                if prev_sys_op is not None:
                    self._evolution_store.sys_operation = prev_sys_op
                self._experience_manager = ExperienceManager(
                    store=self._evolution_store,
                    scorer=self._scorer,
                    language=self._language,
                    skill_ops=self._skill_ops,
                    pending_approval_snapshots=self._pending_approval_snapshots,
                    pending_governance=self._pending_governance,
                    subject_kind="skill",
                )
                self._experience_tracker = ExperienceTracker(
                    store=self._evolution_store,
                    scorer=self._scorer,
                    eval_interval=self._eval_interval,
                )
                if self._manager is not None and self._agent is not None:
                    self._manager.registry.bind_module_to_agent(
                        self,
                        manager=self._manager,
                        agent=self._agent,
                    )
                    self._manager.registry.sync_module_interrupt_specs(self)
        if "disabled_skills" in config:
            self._disabled_skills = _normalize_disabled_skills(config["disabled_skills"])
        if "enabled" in config:
            self._enabled = bool(config["enabled"])
        if "review_interval" in config:
            interval = int(config["review_interval"])
            if interval >= 1:
                self._review_interval = interval

    # ---- Internal helpers ----

    def _ensure_evolve_review_task_available(self) -> None:
        """Avoid returning an active-review prompt when evolve_review_task is not bound."""
        if self._agent is None:
            return
        ability_manager = getattr(self._agent, "ability_manager", None)
        if ability_manager is not None and hasattr(ability_manager, "get"):
            if ability_manager.get("evolve_review_task") is not None:
                return
        raise RuntimeError(
            "SkillEvolutionModule active review requires evolve_review_task to be registered. "
            "Ensure EvolutionManager attached and bound SkillEvolutionModule tools."
        )

    def _active_review_subject(self, skill_name: str) -> dict[str, Any] | None:
        """Resolve subject payload and exclude missing or non-regular (team/swarm) skills."""
        subject = self._subject_payload(skill_name)
        if subject is None:
            return None
        kind = str(subject.get("kind") or "skill").strip().lower()
        if kind in _NON_REGULAR_SKILL_KINDS:
            return None
        return subject

    def _prepare_evolution_review_scope(
        self,
        *,
        source: str,
        subject: dict[str, Any],
        session_id: str,
        member_id: str | None = None,
        team_id: str | None = None,
        user_intent: str = "",
    ):
        """Create a review scope backed by SharedTrajectoryHub's session window."""
        if self._manager is None:
            raise RuntimeError("SkillEvolutionModule is not attached to an EvolutionManager")
        capture = self._manager.get_active_capture(
            session_id=session_id,
            member_id=member_id,
            team_id=team_id,
        )
        if capture is None:
            rail = getattr(self._manager, "_rail", None)
            has_active = bool(rail is not None and rail.has_active_captures())
            if has_active:
                raise RuntimeError("review session does not match the active trajectory scope")
            raise RuntimeError("evolution review must be prepared during an active invoke")

        trajectory = self._manager.trajectory_hub.get_view(
            capture.scope_key,
            TrajectoryViewKind.SESSION_WINDOW,
        )
        if trajectory is None:
            rail = getattr(self._manager, "_rail", None)
            if rail is not None:
                trajectory = rail.get_trajectory(
                    session_id=capture.session_id,
                    member_id=capture.member_id,
                    team_id=capture.team_id,
                )
        if trajectory is None:
            raise RuntimeError("no clean trajectory is available for evolution review")

        self._set_active_evolution(capture.session_id, True)
        return self._review_runtime.create_scope(
            source=source,
            subject=subject,
            session_id=capture.session_id,
            user_intent=user_intent,
            trajectory=trajectory,
        )

    def _subject_payload(self, skill_name: str) -> dict[str, Any] | None:
        resolver = getattr(self._evolution_store, "resolve_subject_payload", None)
        if callable(resolver):
            try:
                payload = resolver(skill_name)
            except Exception:  # noqa: BLE001
                logger.debug("[SkillEvolutionModule] could not resolve subject payload for '%s'", skill_name)
                return None
            if payload is None:
                return None
            if isinstance(payload, dict):
                return payload
        return {"kind": "skill", "name": skill_name}

    def _detect_experience_detail_read(self, inputs: ToolCallInputs) -> str | None:
        tool_name = str(inputs.tool_name or "")
        args = _extract_tool_args(inputs.tool_args)
        if tool_name == "skill_tool":
            skill_name = str(args.get("skill_name", "") or "").strip()
            relative_path = str(args.get("relative_file_path") or "").strip()
            if skill_name and self._is_experience_detail_relative_path(relative_path):
                return skill_name
            return None
        if tool_name.lower() not in _SKILL_READ_TOOLS:
            return None
        file_path = str(args.get("file_path", "") or "").strip()
        if not file_path or "/evolution/" not in file_path.replace("\\", "/"):
            return None
        return self._skill_for_experience_detail_file(file_path)

    def _detect_skill_index_read(self, inputs: ToolCallInputs) -> str | None:
        tool_name = str(inputs.tool_name or "")
        args = _extract_tool_args(inputs.tool_args)
        if tool_name == "skill_tool":
            skill_name = str(args.get("skill_name", "") or "").strip()
            relative_path = str(args.get("relative_file_path") or "SKILL.md").strip()
            if skill_name and self._is_skill_md_path(relative_path):
                return skill_name
            return None
        if tool_name.lower() not in _SKILL_READ_TOOLS:
            return None
        file_path = str(args.get("file_path", "") or "").strip()
        if not file_path:
            return None
        match = _SKILL_MD_RE.search(file_path)
        return match.group(1) if match else None

    def _skill_for_experience_detail_file(self, file_path: str) -> str | None:
        try:
            read_path = Path(file_path).expanduser().resolve()
        except OSError:
            read_path = Path(file_path).expanduser()
        try:
            skill_names = self._evolution_store.list_skill_names()
        except Exception:  # noqa: BLE001
            return None
        for skill_name in skill_names:
            skill_dir = self._evolution_store.resolve_skill_dir(skill_name)
            if skill_dir is None:
                continue
            skill_path = Path(skill_dir).expanduser()
            try:
                relative = read_path.relative_to(skill_path.resolve())
            except (OSError, ValueError):
                continue
            if self._is_experience_detail_relative_path(str(relative)):
                return skill_name
        return None

    @staticmethod
    def _is_experience_detail_relative_path(relative_path: str) -> bool:
        normalized = posixpath.normpath(relative_path.replace("\\", "/")).lstrip("/")
        lowered = normalized.lower()
        if not lowered or lowered == ".":
            return False
        if lowered.startswith("../") or "/../" in lowered:
            return False
        if lowered.startswith("evolution/scripts/"):
            return False
        return lowered.startswith("evolution/") and lowered.endswith(".md")

    @staticmethod
    def _is_skill_md_path(relative_path: str) -> bool:
        normalized = _normalize_skill_relative_file_path(relative_path)
        norm = normalized.replace("\\", "/").removeprefix("./").lower()
        return norm == "skill.md" or norm.endswith("/skill.md")

    @staticmethod
    def _extract_presented_record_ids(content: str) -> list[str]:
        if not content:
            return []
        return list(dict.fromkeys(_EXPERIENCE_RECORD_HEADING_RE.findall(content)))

    @staticmethod
    def _extract_index_record_ids(content: str) -> list[str]:
        if not content:
            return []
        section = content
        start = content.find("<!-- evolution-index-start -->")
        end = content.find("<!-- evolution-index-end -->")
        if start != -1 and end != -1 and end > start:
            section = content[start:end]
        elif "Evolution Experiences" in content:
            section_start = content.find("Evolution Experiences")
            section = content[section_start:]
        return list(dict.fromkeys(_EXPERIENCE_INDEX_ID_RE.findall(section)))

    @classmethod
    def _find_skill_load_anchor(cls, messages: list[dict[str, Any]], skill_name: str) -> int:
        """Return the index of the last SKILL.md load for *skill_name*, or -1."""
        anchor = -1
        for index, msg in enumerate(messages):
            if msg.get("role", "") != "assistant":
                continue
            for tool_call in msg.get("tool_calls", []) or []:
                tool = str(tool_call_name(tool_call) or "").lower()
                arguments = tool_call_arguments(tool_call)
                if arguments is None:
                    arguments = ""
                if tool == "skill_tool":
                    args = _extract_tool_args(arguments)
                    if str(args.get("skill_name") or "").strip() != skill_name:
                        continue
                    rel = _normalize_skill_relative_file_path(str(args.get("relative_file_path") or ""))
                    if cls._is_skill_md_path(rel):
                        anchor = index
                elif tool in _SKILL_READ_TOOLS:
                    args = _extract_tool_args(arguments)
                    file_path = str(args.get("file_path") or args.get("path") or "")
                    matched = _SKILL_MD_RE.search(file_path)
                    if matched and matched.group(1) == skill_name:
                        anchor = index
        return anchor

    @classmethod
    def _format_messages_snippet(
        cls,
        messages: list[dict[str, Any]],
        *,
        start: int = 0,
        max_messages: int = _EVAL_SNIPPET_MAX_MESSAGES,
        max_content_chars: int = _EVAL_SNIPPET_POST_PRESENT_MAX_CHARS,
    ) -> str:
        """Format conversation messages into a scorer-friendly snippet."""
        lines: list[str] = []
        window = messages[start:][-max_messages:]
        for msg in window:
            role = msg.get("role", "unknown")
            content = str(msg.get("content") or "")[:max_content_chars]
            if content:
                lines.append(f"[{role}] {content}")
            if role == "assistant":
                for tool_call in msg.get("tool_calls", []) or []:
                    tool = str(tool_call_name(tool_call) or "")
                    arguments = tool_call_arguments(tool_call)
                    args = str("" if arguments is None else arguments)[:max_content_chars]
                    if tool:
                        lines.append(f"[assistant/tool_call] {tool} {args}")
        return "\n".join(lines)

    @classmethod
    def _build_evaluation_snippet(cls, messages: list[dict[str, Any]], skill_name: str) -> str:
        """Build post-presentation snippet: from last SKILL.md load through turn end."""
        if not messages:
            return ""
        anchor = cls._find_skill_load_anchor(messages, skill_name)
        start = anchor if anchor >= 0 else max(0, len(messages) - _EVAL_SNIPPET_MAX_MESSAGES)
        return cls._format_messages_snippet(messages, start=start)


__all__ = ["SKILL_EVOLUTION_MODULE_ID", "SkillEvolutionModule"]
