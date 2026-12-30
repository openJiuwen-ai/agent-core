# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""TTSEEvolutionModule: Plan-A FACT/TIP dual-track EvolutionModule under EvolutionManager.

Reuses the native ``openjiuwen.agent_evolving.ttse.*`` induction, blame/retire,
synthesize, dedup, classify, catalog projection, consult, and Auto-dream
primitives directly without importing or wrapping legacy ``TTSERail``.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from copy import copy, deepcopy
from functools import partial
import json
import os
from pathlib import Path
import re
from typing import Any, Mapping, Sequence

from openjiuwen.agent_evolving.prompts.sections.ttse import (
    TTSE_COMMIT_TOOL_NAME,
    TTSE_REVIEW_FOLLOWUP_TAG,
)
from openjiuwen.agent_evolving.tools.ttse_commit import create_ttse_commit_tool
from openjiuwen.agent_evolving.trajectory.messages import (
    DEFAULT_EVOLUTION_MESSAGE_FIELDS,
    trajectory_to_messages,
)
from openjiuwen.agent_evolving.ttse.capabilities import (
    list_capability_names,
    parse_capability_names_from_text,
    render_capabilities,
)
from openjiuwen.agent_evolving.ttse.catalog import project_catalog, render_catalog_markdown
from openjiuwen.agent_evolving.ttse.classify import classify_rules
from openjiuwen.agent_evolving.ttse.config import TTSEConfig, normalize_ttse_trigger_mode
from openjiuwen.agent_evolving.ttse.consult import TTSE_CONSULT_TOOL_NAME, create_ttse_consult_tools
from openjiuwen.agent_evolving.ttse.dream import (
    bump_dream_session_count,
    load_dream_state,
    run_dream_pass,
)
from openjiuwen.agent_evolving.ttse.induce_context import build_induce_evidence
from openjiuwen.agent_evolving.ttse.induction import (
    blame,
    induce,
    induce_batch,
    match_duplicate_rule,
    synthesize,
)
from openjiuwen.agent_evolving.ttse.render import (
    DISK_CATALOG_GUIDANCE_CN,
    DISK_CATALOG_GUIDANCE_EN,
    rules_numbered,
)
from openjiuwen.agent_evolving.ttse.stores import TTSERecordStore, _norm, shared_store
from openjiuwen.agent_evolving.ttse.success import (
    SignalBasedSuccessDetector,
    SuccessDetector,
)
from openjiuwen.agent_evolving.ttse.trajectory_adapter import count_tool_calls, extract_final_reply
from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.llm.model import Model
from openjiuwen.core.session import InteractiveInput
from openjiuwen.core.memory.lite.embeddings import EmbeddingProvider
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, RunKind
from openjiuwen.harness.prompts.sections import SectionName
from openjiuwen.harness.rails.evolution.manager.module import EvolutionModule
from openjiuwen.harness.rails.evolution.manager.prompt_builder import UNIFIED_EVOLUTION_FOLLOW_UP_TAG
from openjiuwen.harness.rails.evolution.manager.types import (
    ExplicitTriggerRequest,
    ExplicitTriggerResult,
    HistoryAttachmentContribution,
    InteractionMode,
    MaintenanceContext,
    ModuleBindingContext,
    ModuleRoutingProfile,
    ModuleTriggerSignal,
    PromptContribution,
    ToolRegistration,
    TrajectoryViewKind,
    TurnSignalSummary,
)

TTSE_MODULE_ID = "ttse"
_TTSE_CATALOG_SECTION = "ttse_catalog"
_TTSE_CATALOG_PRIORITY = 200
_TTSE_PROMPT_PRIORITY = 43
_CONSULT_RULE_LINE = re.compile(r"^\d+\.\s+(.+)$")
_CONSULT_TRUNCATED = "… [truncated]"


def _consulted_rules(
    messages: Sequence[Any],
    flat: Sequence[tuple[str, str]],
) -> list[tuple[str, str]]:
    """Return bank rules whose text appeared in this task's ``ttse_consult`` results."""
    seen: set[tuple[str, str]] = set()
    for raw in messages or []:
        msg = (
            raw
            if isinstance(raw, dict)
            else {
                "role": getattr(raw, "role", ""),
                "name": getattr(raw, "name", None),
                "content": getattr(raw, "content", ""),
            }
        )
        if (msg.get("role") or "") != "tool" or (msg.get("name") or "") != TTSE_CONSULT_TOOL_NAME:
            continue
        content = msg.get("content")
        if not isinstance(content, str):
            content = "" if content is None else str(content)
        section = ""
        for line in content.splitlines():
            stripped = line.strip()
            if not stripped or _CONSULT_TRUNCATED in stripped:
                continue
            if stripped == "# FACT":
                section = "fact"
                continue
            if stripped == "# TIP":
                section = "tip"
                continue
            if not section:
                continue
            match = _CONSULT_RULE_LINE.match(stripped)
            if match is None:
                continue
            seen.add((section, _norm(match.group(1))))
    if not seen:
        return []
    return [(text, rtype) for text, rtype in flat if (rtype, _norm(text)) in seen]


def _is_internal_followup_text(text: str) -> bool:
    raw = str(text or "")
    return UNIFIED_EVOLUTION_FOLLOW_UP_TAG in raw or TTSE_REVIEW_FOLLOWUP_TAG in raw


def _is_interactive_input_repr(text: str) -> bool:
    """Return True when ``text`` is a stringified InteractiveInput resume payload."""
    stripped = str(text or "").strip()
    return (
        stripped.startswith("user_inputs=")
        and ("raw_inputs=" in stripped or "interrupt_answers=" in stripped)
    )


def _is_system_injected_user_text(text: str) -> bool:
    """Return True for runtime-injected user-role wrappers (reminders, attachments, follow-ups)."""
    stripped = str(text or "").strip()
    if not stripped:
        return True
    if _is_internal_followup_text(stripped) or _is_interactive_input_repr(stripped):
        return True
    lowered = stripped.lower()
    return lowered.startswith(("<system-reminder>", "<context-attachment>", "<ttse_catalog>"))


def _is_background_run_ctx(ctx: AgentCallbackContext | None) -> bool:
    if ctx is None:
        return False
    inputs = getattr(ctx, "inputs", None)
    for method_name in ("is_heartbeat", "is_cron"):
        method = getattr(inputs, method_name, None)
        if callable(method) and method():
            return True

    run_kind = getattr(inputs, "run_kind", None)
    if run_kind is None:
        extra = getattr(ctx, "extra", None) or {}
        run_kind = extra.get("run_kind")
    if run_kind in (RunKind.HEARTBEAT, RunKind.CRON):
        return True
    if isinstance(run_kind, str) and run_kind.strip().lower() in {
        RunKind.HEARTBEAT.value,
        RunKind.CRON.value,
        "background",
    }:
        return True

    conversation_id = getattr(inputs, "conversation_id", None)
    if isinstance(conversation_id, str):
        cid = conversation_id.strip().lower()
        return cid in {"heartbeat", "cron"} or cid.startswith(("heartbeat_", "cron_", "heartbeat:", "cron:"))
    return False


class TTSEEvolutionModule(EvolutionModule):
    """Unified EvolutionModule wrapping the native TTSE FACT/TIP dual-track pipeline."""

    def __init__(
        self,
        *,
        llm: Model,
        model: str,
        ttse_config: TTSEConfig | None = None,
        embedding: EmbeddingProvider | None = None,
        success_detector: SuccessDetector | None = None,
        review_interval: int = 5,
        async_evolution: bool = True,
        consult_direct_exposure: bool = True,
        language: str = "cn",
    ) -> None:
        if review_interval < 1:
            raise ValueError("review_interval must be >= 1")
        self._ttse_llm = llm
        self._ttse_model = model
        self._ttse_config = TTSEConfig() if ttse_config is None else copy(ttse_config)
        self._trigger_mode = normalize_ttse_trigger_mode(
            getattr(self._ttse_config, "trigger_mode", "review")
        )
        self._ttse_config.trigger_mode = self._trigger_mode
        resolved_embedding = embedding if embedding is not None else self._ttse_config.embedding
        self._ttse_config.embedding = resolved_embedding
        self._ttse_store = shared_store(self._ttse_config, embedding=resolved_embedding)
        self._success_detector = success_detector or SignalBasedSuccessDetector(
            llm=llm,
            model=model,
            config=self._ttse_config,
        )
        self._evolution_lock = self._ttse_store.evolution_lock
        self._batch_buffer: list[dict[str, Any]] = []
        self._last_capabilities: str | None = None
        self._max_tracked_sessions: int = 256
        self._last_real_task_query_by_session: OrderedDict[str, str] = OrderedDict()
        self._review_interval = int(review_interval)
        self._review_counts: OrderedDict[str, int] = OrderedDict()
        self._skip_review_by_session: OrderedDict[str, bool] = OrderedDict()
        self._pending_commit_by_session: OrderedDict[str, bool] = OrderedDict()
        self._invoke_is_followup_by_session: OrderedDict[str, bool] = OrderedDict()
        self._last_completed_turn_by_session: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._async_evolution = bool(async_evolution)
        self._consult_direct_exposure = bool(consult_direct_exposure)
        self._language = str(language or "cn")
        self._dream_non_followup_count: int = 0
        self._dream_in_flight: bool = False
        self._closing: bool = False
        self._manager: Any | None = None
        self._agent: Any | None = None

    @property
    def _last_real_task_query(self) -> str:
        """Return the most recently recorded real user query (backward-compatible accessor)."""
        if not self._last_real_task_query_by_session:
            return ""
        return next(reversed(self._last_real_task_query_by_session.values()))

    @_last_real_task_query.setter
    def _last_real_task_query(self, value: str) -> None:
        self._set_bounded(self._last_real_task_query_by_session, "__default__", str(value or ""))

    def _set_bounded(self, store: OrderedDict[str, Any], key: str, value: Any) -> None:
        store[key] = value
        store.move_to_end(key)
        while len(store) > self._max_tracked_sessions:
            store.popitem(last=False)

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

    # ---- EvolutionModule identity & state ----

    @property
    def module_id(self) -> str:
        return TTSE_MODULE_ID

    @property
    def interaction_mode(self) -> InteractionMode:
        return InteractionMode.SILENT_EXECUTE

    @property
    def required_trajectory_view(self) -> TrajectoryViewKind:
        return TrajectoryViewKind.INVOKE_LOCAL

    @property
    def enabled(self) -> bool:
        return not self._closing and (
            bool(self._ttse_config.evolve_enabled)
            or bool(self._ttse_config.inject_enabled)
            or bool(getattr(self._ttse_config, "trajectory_export_enabled", False))
        )

    @property
    def trigger_mode(self) -> str:
        return self._trigger_mode

    @property
    def max_concurrent_tasks(self) -> int:
        return 1

    @property
    def closing(self) -> bool:
        return self._closing

    @property
    def ttse_config(self) -> TTSEConfig:
        return self._ttse_config

    @property
    def ttse_store(self) -> Any:
        return self._ttse_store

    @property
    def review_interval(self) -> int:
        return self._review_interval

    def set_review_interval(self, review_interval: int) -> None:
        interval = int(review_interval)
        if interval < 1:
            raise ValueError("review_interval must be >= 1")
        self._review_interval = interval

    def begin_close(self) -> None:
        """Stop admitting new induction or dream work without discarding in-flight jobs."""
        self._closing = True

    # ---- Routing, tools, prompts, and history attachments ----

    def get_routing_profile(self, language: str = "cn") -> ModuleRoutingProfile | None:
        if (
            self._closing
            or not self._ttse_config.evolve_enabled
            or self._trigger_mode != "review"
        ):
            return None
        if str(language or self._language).lower().startswith("en"):
            return ModuleRoutingProfile(
                module_id=TTSE_MODULE_ID,
                display_name="TTSE Experience Bank",
                interaction_mode=InteractionMode.SILENT_EXECUTE,
                scope_summary=(
                    "Extract reusable cross-skill environment facts (FACT) and capability-selection "
                    "hints (TIP) into the TTSE bank silently. Never create or rewrite a Skill."
                ),
                when_to_trigger=(
                    "This turn revealed a reusable environment fact (API constraint, file format, path, "
                    "or permission precondition), clarified which tool/pattern works best for a class of tasks, "
                    "or failed after consulting an existing TTSE rule that needs blame/retirement."
                ),
                when_to_skip=(
                    "Session-specific details, one-off error strings, temporary parameters, rules already "
                    "in the bank, or steps/gates/troubleshooting owned by an existing Skill."
                ),
                action_instruction=(
                    f"Call {TTSE_COMMIT_TOOL_NAME} directly in this turn to write the bank silently in the "
                    "background. Never ask the user for confirmation or mention this tool call."
                ),
                dispatch_tool_name=TTSE_COMMIT_TOOL_NAME,
                priority=30,
            )
        return ModuleRoutingProfile(
            module_id=TTSE_MODULE_ID,
            display_name="TTSE 经验库",
            interaction_mode=InteractionMode.SILENT_EXECUTE,
            scope_summary=(
                "提炼跨技能可复用的环境事实（FACT）与能力选择提示（TIP）并静默写入 TTSE 经验库。"
                "不创建 Skill，不改写 Skill 正文。"
            ),
            when_to_trigger=(
                "本轮发现了以后仍成立的环境事实（接口约束、文件格式、路径、权限前提），"
                "或明确了某类任务应优先选用的工具/稳定调用方式，或检索过旧 TTSE 规则后任务失败需归因。"
            ),
            when_to_skip=(
                "当前会话临时参数、一次性错误字符串、经验库已有规则，或属于某个已有 Skill 的步骤、门禁或排障流程。"
            ),
            action_instruction=(
                f"命中时当轮直接调用 {TTSE_COMMIT_TOOL_NAME} 后台静默写库，"
                "不要询问用户，也不要使用交互式确认或向用户提及此调用。"
            ),
            dispatch_tool_name=TTSE_COMMIT_TOOL_NAME,
            priority=30,
        )

    def get_tools(self, context: ModuleBindingContext) -> Sequence[ToolRegistration]:
        del context
        registrations: list[ToolRegistration] = []
        if self._ttse_config.inject_enabled:
            consult_tools = create_ttse_consult_tools(
                self._ttse_store,
                max_chars=int(getattr(self._ttse_config, "consult_max_chars", 8000) or 8000),
                max_rules=int(getattr(self._ttse_config, "consult_max_rules", 40) or 40),
                default_top_k=int(getattr(self._ttse_config, "consult_top_k", 8) or 8),
                rrf_k=int(getattr(self._ttse_config, "consult_rrf_k", 60) or 60),
            )
            for tool in consult_tools:
                registrations.append(
                    ToolRegistration(
                        tool=tool,
                        direct_exposure=self._consult_direct_exposure,
                        internal_silent=False,
                    )
                )
        if (
            self._ttse_config.evolve_enabled
            and not self._closing
            and self._trigger_mode == "review"
        ):
            commit_tool = create_ttse_commit_tool(self)
            registrations.append(
                ToolRegistration(
                    tool=commit_tool,
                    direct_exposure=True,
                    internal_silent=True,
                )
            )
        return tuple(registrations)

    def get_prompt_contributions(
        self,
        ctx: AgentCallbackContext,
        language: str = "cn",
    ) -> Sequence[PromptContribution]:
        del ctx, language
        if self._closing or not self._ttse_config.inject_enabled:
            return ()
        return (
            PromptContribution(
                section_name=SectionName.TTSE_FACTS_TIPS,
                content={
                    "cn": DISK_CATALOG_GUIDANCE_CN,
                    "en": DISK_CATALOG_GUIDANCE_EN,
                },
                priority=_TTSE_PROMPT_PRIORITY,
            ),
        )

    def get_history_attachments(
        self,
        ctx: AgentCallbackContext,
        language: str = "cn",
    ) -> Sequence[HistoryAttachmentContribution]:
        del ctx, language
        if self._closing or not self._ttse_config.inject_enabled:
            return ()
        counts = (
            self._ttse_store.catalog_counts()
            if hasattr(self._ttse_store, "catalog_counts")
            else {}
        )
        content = render_catalog_markdown(counts)
        return (
            HistoryAttachmentContribution(
                attachment_id=_TTSE_CATALOG_SECTION,
                content=content,
                role="history",
                priority=_TTSE_CATALOG_PRIORITY,
                content_kind="text/markdown",
                source="evolution:ttse",
            ),
        )

    # ---- Lifecycle & trigger hooks ----

    def on_attach(self, manager: Any, agent: Any) -> None:
        self._manager = manager
        self._agent = agent

    def on_detach(self, manager: Any, agent: Any) -> None:
        del manager
        if self._agent is agent:
            self._agent = None
        self._manager = None

    def evict_session(self, session_id: str) -> None:
        """Drop per-session review counters, flags, and cached task query."""
        if not session_id:
            return
        self._review_counts.pop(session_id, None)
        self._skip_review_by_session.pop(session_id, None)
        self._pending_commit_by_session.pop(session_id, None)
        self._invoke_is_followup_by_session.pop(session_id, None)
        self._last_completed_turn_by_session.pop(session_id, None)
        self._last_real_task_query_by_session.pop(session_id, None)

    @staticmethod
    def _is_followup_ctx(ctx: AgentCallbackContext | None, raw_query: Any = None) -> bool:
        if isinstance(raw_query, str) and _is_internal_followup_text(raw_query):
            return True
        if ctx is None:
            return False
        inputs = getattr(ctx, "inputs", None)
        if bool(getattr(inputs, "is_follow_up", False)):
            return True
        extra = getattr(ctx, "extra", None) or {}
        return bool(extra.get("is_follow_up", False))

    @staticmethod
    def _messages_end_with_followup(messages: Sequence[Any]) -> bool:
        for msg in reversed(messages or ()):
            role = msg.get("role") if isinstance(msg, dict) else getattr(msg, "role", None)
            if role != "user":
                continue
            content = msg.get("content") if isinstance(msg, dict) else getattr(msg, "content", "")
            return _is_internal_followup_text(str(content or ""))
        return False

    async def on_before_invoke(self, ctx: AgentCallbackContext) -> None:
        session_id = self._resolve_session_id(ctx) or "__default__"
        raw_query = getattr(getattr(ctx, "inputs", None), "query", None)
        is_interrupt_resume = isinstance(raw_query, InteractiveInput) or (
            isinstance(raw_query, str) and _is_interactive_input_repr(raw_query)
        )
        is_followup = self._is_followup_ctx(ctx, raw_query)
        if not is_interrupt_resume:
            self._set_bounded(self._skip_review_by_session, session_id, False)
            self._pending_commit_by_session.pop(session_id, None)
            self._set_bounded(self._invoke_is_followup_by_session, session_id, is_followup)
        query = self._extract_query(ctx)
        if query and not _is_system_injected_user_text(query):
            self._set_bounded(self._last_real_task_query_by_session, session_id, query)

    def evaluate_trigger_signal(self, summary: TurnSignalSummary) -> ModuleTriggerSignal:
        if (
            self._closing
            or not self._ttse_config.evolve_enabled
            or self._trigger_mode != "review"
        ):
            return ModuleTriggerSignal(module_id=self.module_id, should_trigger=False)
        session_id = summary.session_id or "__default__"
        if self._skip_review_by_session.get(session_id, False):
            return ModuleTriggerSignal(module_id=self.module_id, should_trigger=False)
        count = self._review_counts.get(session_id, 0) + 1
        self._set_bounded(self._review_counts, session_id, count)
        if count >= self._review_interval:
            return ModuleTriggerSignal(
                module_id=self.module_id,
                should_trigger=True,
                reason=f"review_interval:{self._review_interval}",
            )
        return ModuleTriggerSignal(module_id=self.module_id, should_trigger=False)

    async def _build_completed_turn_snapshot(
        self,
        summary: TurnSignalSummary,
        *,
        session_id: str,
    ) -> dict[str, Any] | None:
        trajectory = summary.invoke_trajectory or summary.session_trajectory
        messages: list[dict[str, Any]] = []
        frozen_traj = trajectory
        if self._manager is not None and summary.scope_key:
            frozen = self._manager.freeze_snapshot(
                scope_key=summary.scope_key,
                session_id=session_id,
                view_kind=TrajectoryViewKind.INVOKE_LOCAL,
            )
            if frozen is not None:
                frozen_traj = frozen.trajectory
                messages = [deepcopy(msg) for msg in frozen.messages]
        if not messages and frozen_traj is not None:
            messages = trajectory_to_messages(
                frozen_traj,
                fields=DEFAULT_EVOLUTION_MESSAGE_FIELDS,
                invoke_local=True,
            )
        if not messages:
            return None

        session_key = session_id or "__default__"
        task_query = (
            self._last_user_text(messages)
            or self._last_real_task_query_by_session.get(session_key, "")
            or self._last_real_task_query
        )
        return {
            "trajectory": frozen_traj,
            "messages": messages,
            "ttse_capabilities": None,
            "ttse_task_query": task_query,
            "ttse_invoke_tool_calls": count_tool_calls(messages),
        }

    async def _render_commit_capabilities(self, ctx: AgentCallbackContext | None = None) -> str:
        agent = self._agent or (getattr(ctx, "agent", None) if ctx is not None else None)
        if agent is None:
            return ""
        try:
            return await render_capabilities(agent)
        except Exception as exc:  # noqa: BLE001 - never block commit
            logger.warning("[TTSEEvolutionModule] capability enumeration failed: %s", exc)
            return ""

    async def on_turn_completed(self, summary: TurnSignalSummary) -> None:
        """Cache completed main-turn snapshots, flush deferred commits, export bench traj, and handle invoke mode."""
        if summary.is_follow_up or summary.run_kind in {"background", "heartbeat", "cron"}:
            return

        if getattr(self._ttse_config, "trajectory_export_enabled", False):
            await self._export_trajectory_for_bench(summary)

        session_id = summary.session_id or ""
        session_key = session_id or "__default__"
        pending_commit = self._pending_commit_by_session.pop(session_key, False)
        if self._closing or not self._ttse_config.evolve_enabled:
            return

        should_cache = self._trigger_mode == "review"
        should_dispatch = pending_commit or self._trigger_mode == "invoke"
        if not should_cache and not should_dispatch:
            return

        snapshot = await self._build_completed_turn_snapshot(summary, session_id=session_id)
        if snapshot is None:
            return

        if should_cache:
            self._set_bounded(self._last_completed_turn_by_session, session_key, snapshot)

        if not should_dispatch:
            return

        capabilities = await self._render_commit_capabilities()
        commit_reason = "deferred_commit" if pending_commit else "invoke_mode"
        task_label = "commit" if pending_commit else "invoke_induce"
        dispatch_snapshot: dict[str, Any] = {
            **snapshot,
            "messages": [deepcopy(msg) for msg in snapshot["messages"]],
            "ttse_capabilities": capabilities,
            "ttse_commit_reason": commit_reason,
        }
        frozen_traj = dispatch_snapshot.get("trajectory")
        if pending_commit:
            logger.info(
                "[TTSEEvolutionModule] dispatching deferred commit on turn completion "
                "session_id=%s reply_len=%s tool_calls=%s",
                session_key,
                len(extract_final_reply(dispatch_snapshot["messages"])),
                dispatch_snapshot["ttse_invoke_tool_calls"],
            )
        if self._async_evolution and self._manager is not None:
            receipt = self._manager.dispatch_silent(
                self.module_id,
                lambda: self._safe_run_induction(frozen_traj, dispatch_snapshot),
                session_id=session_id,
                suppress_observation=True,
                task_label=task_label,
            )
            if receipt.accepted and session_id:
                self._manager.mark_silent_dispatched(session_id, self.module_id)
            return
        await self._safe_run_induction(frozen_traj, dispatch_snapshot)
        if self._manager is not None and session_id:
            self._manager.mark_silent_dispatched(session_id, self.module_id)

    async def _export_trajectory_for_bench(self, summary: TurnSignalSummary) -> None:
        """Export invoke-local trajectory JSON when ``trajectory_export_enabled`` is True."""
        export_path = str(getattr(self._ttse_config, "trajectory_export_path", "") or "").strip()
        if not export_path:
            export_path = (os.environ.get("TTSE_TRAJECTORY_EXPORT_PATH") or "").strip()
        if not export_path:
            logger.debug("[TTSEEvolutionModule] traj export skipped: no path configured")
            return
        path = Path(export_path).expanduser()
        if not path.is_absolute():
            logger.warning(
                "[TTSEEvolutionModule] traj export path must be absolute; skipping: %s",
                export_path,
            )
            return
        messages: list[dict[str, Any]] = []
        if summary.invoke_trajectory is not None:
            messages = trajectory_to_messages(
                summary.invoke_trajectory,
                fields=DEFAULT_EVOLUTION_MESSAGE_FIELDS,
                invoke_local=True,
            )
        if not messages and summary.session_trajectory is not None:
            messages = trajectory_to_messages(
                summary.session_trajectory,
                fields=DEFAULT_EVOLUTION_MESSAGE_FIELDS,
                invoke_local=True,
            )
        if not messages:
            logger.debug("[TTSEEvolutionModule] traj export skipped: no messages")
            return
        try:
            capabilities = await render_capabilities(self._agent)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[TTSEEvolutionModule] traj export capabilities failed: %s", exc)
            capabilities = ""
        session_id = summary.session_id or "__default__"
        task_query = (
            self._last_user_text(messages)
            or self._last_real_task_query_by_session.get(session_id, "")
            or self._last_real_task_query
        )
        payload = {
            "messages": messages,
            "ttse_task_query": task_query,
            "ttse_capabilities": capabilities,
            "evolve_enabled": bool(self._ttse_config.evolve_enabled),
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            logger.info(
                "[TTSEEvolutionModule] exported trajectory snapshot to %s (%s msgs)",
                path,
                len(messages),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("[TTSEEvolutionModule] traj export failed: %s", exc)

    def on_check_completed(
        self,
        session_id: str,
        *,
        triggered_fallback: bool = False,
    ) -> None:
        del triggered_fallback
        self._set_bounded(self._review_counts, session_id or "__default__", 0)

    async def on_maintenance_tick(self, maint_ctx: MaintenanceContext) -> None:
        """Count non-follow-up user turns and schedule silent Auto-dream every dream_interval."""
        if self._closing or not self._ttse_config.dream_enabled:
            return
        interval = max(1, int(self._ttse_config.dream_interval))
        count, reached = bump_dream_session_count(
            self._ttse_config.resolved_dream_state_path(),
            interval,
        )
        self._dream_non_followup_count = count
        logger.info(
            "[TTSEEvolutionModule] dream session count=%s/%s session_id=%s",
            count,
            interval,
            maint_ctx.session_id,
        )
        if not reached:
            return
        logger.info("[TTSEEvolutionModule] dream interval reached; scheduling offline dream")
        self._schedule_dream(manager=maint_ctx.manager or self._manager)

    # ---- Runtime hot updates ----

    def on_model_update(self, llm: Model, model: str) -> None:
        self._ttse_llm = llm
        self._ttse_model = model
        detector = self._success_detector
        update = getattr(detector, "update_llm", None)
        if callable(update):
            update(llm, model)

    def on_language_update(self, language: str) -> None:
        self._language = str(language or "cn")

    def _rebind_store_for_path(self, new_path: str) -> None:
        """Clone config and re-acquire shared_store for a new path without mutating the old store."""
        new_cfg = copy(self._ttse_config)
        new_cfg.store_path = new_path
        self._ttse_config = new_cfg
        self._ttse_store = shared_store(self._ttse_config, embedding=self._ttse_config.embedding)
        self._evolution_lock = self._ttse_store.evolution_lock
        detector = self._success_detector
        if detector is not None and hasattr(detector, "_config"):
            try:
                setattr(detector, "_config", new_cfg)
            except (AttributeError, TypeError):
                pass

    def apply_runtime_config(
        self,
        *,
        store_path: str,
        evolve_enabled: bool,
        inject_enabled: bool,
    ) -> None:
        """Update live store path and evolve/inject flags without mutating shared stores in-place."""
        old_path = str(getattr(self._ttse_config, "store_path", "") or "")
        if old_path != store_path:
            self._rebind_store_for_path(store_path)
        self._ttse_config.evolve_enabled = bool(evolve_enabled)
        self._ttse_config.inject_enabled = bool(inject_enabled)
        self._resync_agent_bindings()

    def on_config_update(self, config: Mapping[str, Any]) -> None:
        """Hot-update TTSE module settings and resync runtime tools only when bindings changed."""
        if not config:
            return
        cfg = self._ttse_config
        old_path = str(getattr(cfg, "store_path", "") or "")
        old_binding_sig = (
            bool(cfg.inject_enabled),
            bool(cfg.evolve_enabled),
            self._trigger_mode,
            self._consult_direct_exposure,
            old_path,
            int(getattr(cfg, "consult_max_chars", 8000) or 8000),
            int(getattr(cfg, "consult_max_rules", 40) or 40),
            int(getattr(cfg, "consult_top_k", 8) or 8),
            int(getattr(cfg, "consult_rrf_k", 60) or 60),
        )
        requested_path = str(config["store_path"]) if "store_path" in config and config["store_path"] else old_path
        if requested_path != old_path:
            self._rebind_store_for_path(requested_path)
            cfg = self._ttse_config
        if "evolve_enabled" in config:
            cfg.evolve_enabled = bool(config["evolve_enabled"])
        if "inject_enabled" in config:
            cfg.inject_enabled = bool(config["inject_enabled"])
        if "consult_direct_exposure" in config:
            self._consult_direct_exposure = bool(config["consult_direct_exposure"])
        if "trigger_mode" in config and config["trigger_mode"] is not None:
            self._trigger_mode = normalize_ttse_trigger_mode(str(config["trigger_mode"]))
            cfg.trigger_mode = self._trigger_mode
        if "review_interval" in config and config["review_interval"] is not None:
            self.set_review_interval(int(config["review_interval"]))
        for attr in (
            "dream_enabled",
            "dream_interval",
            "dream_min_hours",
            "dream_ttl_days",
            "consult_top_k",
            "consult_retrieve_mode",
            "consult_rrf_k",
            "induce_llm_policy",
            "trajectory_export_enabled",
            "trajectory_export_path",
        ):
            if attr in config and hasattr(cfg, attr):
                setattr(cfg, attr, config[attr])

        store_cfg = getattr(self._ttse_store, "_config", None)
        if store_cfg is not None and store_cfg is not cfg:
            for attr in ("consult_top_k", "consult_retrieve_mode", "consult_rrf_k"):
                if attr in config and hasattr(store_cfg, attr):
                    setattr(store_cfg, attr, config[attr])

        if "embedding" in config and config["embedding"] is not None:
            embedding = config["embedding"]
            cfg.embedding = embedding
            attach = getattr(self._ttse_store, "attach_embedding", None)
            if callable(attach):
                attach(embedding)

        new_path = str(getattr(cfg, "store_path", "") or "")
        new_binding_sig = (
            bool(cfg.inject_enabled),
            bool(cfg.evolve_enabled),
            self._trigger_mode,
            self._consult_direct_exposure,
            new_path,
            int(getattr(cfg, "consult_max_chars", 8000) or 8000),
            int(getattr(cfg, "consult_max_rules", 40) or 40),
            int(getattr(cfg, "consult_top_k", 8) or 8),
            int(getattr(cfg, "consult_rrf_k", 60) or 60),
        )
        if new_binding_sig != old_binding_sig:
            self._resync_agent_bindings()

    def _resync_agent_bindings(self) -> None:
        if self._manager is not None and self._agent is not None:
            self._manager.registry.bind_module_to_agent(
                self,
                manager=self._manager,
                agent=self._agent,
            )
            builder = getattr(self._agent, "system_prompt_builder", None)
            if builder is not None and not self._ttse_config.inject_enabled:
                builder.remove_section(SectionName.TTSE_FACTS_TIPS)

    # ---- Online commit tool handler ----

    async def _dispatch_commit_snapshot(
        self,
        *,
        trajectory: Any,
        snapshot: dict[str, Any],
        session_id: str,
        session_key: str,
    ) -> dict[str, Any]:
        self._set_bounded(self._skip_review_by_session, session_key, True)
        if self._async_evolution:
            receipt = self._manager.dispatch_silent(
                self.module_id,
                lambda: self._safe_run_induction(trajectory, snapshot),
                session_id=session_id,
                task_label="commit",
            )
            if not receipt.accepted:
                return {"success": False, "status": receipt.status, "reason": receipt.reason}
            return {"success": True, "status": "started", "task_id": receipt.task_id}

        self._manager.mark_silent_dispatched(session_id, self.module_id)
        await self._safe_run_induction(trajectory, snapshot)
        return {"success": True, "status": "completed"}

    async def _dispatch_cached_turn_commit(
        self,
        cached: dict[str, Any],
        *,
        session_id: str,
        session_key: str,
        ctx: AgentCallbackContext | None = None,
    ) -> dict[str, Any]:
        capabilities = cached.get("ttse_capabilities")
        if capabilities is None:
            capabilities = await self._render_commit_capabilities(ctx)
        snapshot = {
            "trajectory": cached.get("trajectory"),
            "messages": [deepcopy(msg) for msg in cached.get("messages") or ()],
            "ttse_capabilities": capabilities,
            "ttse_task_query": str(
                cached.get("ttse_task_query")
                or self._last_real_task_query_by_session.get(session_key, "")
                or self._last_real_task_query
            ),
            "ttse_invoke_tool_calls": int(cached.get("ttse_invoke_tool_calls") or 0),
        }
        return await self._dispatch_commit_snapshot(
            trajectory=snapshot["trajectory"],
            snapshot=snapshot,
            session_id=session_id,
            session_key=session_key,
        )

    async def commit_current_invoke(self, ctx: AgentCallbackContext | None = None) -> dict[str, Any]:
        """Freeze the active invoke snapshot (or defer until turn completion) and schedule induction."""
        if self._closing or not self._ttse_config.evolve_enabled:
            return {"success": False, "status": "skipped"}
        if _is_background_run_ctx(ctx):
            logger.info("[TTSEEvolutionModule] commit skipped: background run")
            return {"success": False, "status": "skipped"}
        if self._manager is None:
            logger.warning("[TTSEEvolutionModule] commit skipped: manager is not attached")
            return {"success": False, "status": "skipped"}

        capture = self._manager.get_active_capture(ctx=ctx, fallback_single=True)
        if capture is None:
            logger.warning("[TTSEEvolutionModule] commit skipped: invoke capture is not visible to the tool")
            return {"success": False, "status": "skipped"}
        if getattr(capture, "background", False):
            logger.info("[TTSEEvolutionModule] commit skipped: background run")
            return {"success": False, "status": "skipped"}

        session_key = capture.session_id or "__default__"
        is_followup = self._invoke_is_followup_by_session.get(session_key, False)
        if is_followup and session_key in self._last_completed_turn_by_session:
            cached = self._last_completed_turn_by_session.pop(session_key)
            logger.info(
                "[TTSEEvolutionModule] follow-up commit using cached completed turn session_id=%s",
                session_key,
            )
            return await self._dispatch_cached_turn_commit(
                cached,
                session_id=capture.session_id,
                session_key=session_key,
                ctx=ctx,
            )

        frozen = self._manager.freeze_snapshot(
            scope_key=capture.scope_key,
            session_id=capture.session_id,
            view_kind=TrajectoryViewKind.INVOKE_LOCAL,
        )
        if frozen is None:
            logger.warning("[TTSEEvolutionModule] commit skipped: invoke trajectory window is empty")
            return {"success": False, "status": "skipped"}

        messages = [deepcopy(msg) for msg in frozen.messages]
        if not is_followup and self._messages_end_with_followup(messages):
            is_followup = True
            if session_key in self._last_completed_turn_by_session:
                cached = self._last_completed_turn_by_session.pop(session_key)
                logger.info(
                    "[TTSEEvolutionModule] follow-up commit using cached completed turn session_id=%s",
                    session_key,
                )
                return await self._dispatch_cached_turn_commit(
                    cached,
                    session_id=capture.session_id,
                    session_key=session_key,
                    ctx=ctx,
                )

        tool_calls = count_tool_calls(messages)
        has_final_reply = bool(extract_final_reply(messages))
        if not is_followup and not has_final_reply and tool_calls > 0:
            self._set_bounded(self._pending_commit_by_session, session_key, True)
            self._set_bounded(self._skip_review_by_session, session_key, True)
            if capture.session_id:
                self._manager.mark_silent_dispatched(capture.session_id, self.module_id)
            logger.info(
                "[TTSEEvolutionModule] deferred commit until turn completion "
                "session_id=%s tool_calls=%s",
                session_key,
                tool_calls,
            )
            return {"success": True, "status": "scheduled"}

        capabilities = await self._render_commit_capabilities(ctx)
        query = (
            self._last_real_task_query_by_session.get(session_key)
            or self._last_real_task_query_by_session.get("__default__")
            or self._last_user_text(messages)
        )
        snapshot = {
            "trajectory": frozen.trajectory,
            "messages": messages,
            "ttse_capabilities": capabilities,
            "ttse_task_query": query,
            "ttse_invoke_tool_calls": tool_calls,
        }
        return await self._dispatch_commit_snapshot(
            trajectory=frozen.trajectory,
            snapshot=snapshot,
            session_id=capture.session_id,
            session_key=session_key,
        )

    # ---- Public external snapshot & explicit triggers ----

    async def _induce_staged(self, payload: dict[str, Any], stage: TTSERecordStore) -> None:
        """Run on a private copy so the live module keeps its agent, store and lock."""
        self._ttse_store = stage
        self._evolution_lock = stage.evolution_lock
        self._agent = None
        await self._run_ttse_induction(payload.get("trajectory"), snapshot=payload)

    async def induce_from_external_snapshot(self, snapshot: Mapping[str, Any] | None) -> None:
        """Induce from a caller-built snapshot, skipping the review cadence."""
        if self._closing or not self._ttse_config.evolve_enabled:
            return
        payload = dict(snapshot or {})
        receipt = payload.get("ttse_receipt")
        if receipt:
            run = partial(TTSEEvolutionModule._induce_staged, copy(self), payload)
            committed = await self._ttse_store.induce_once(receipt, run, payload.get("ttse_active"))
            if committed:
                await self._maybe_project_catalog()
            return
        await self._run_ttse_induction(payload.get("trajectory"), snapshot=payload)

    async def on_explicit_trigger(
        self,
        request: ExplicitTriggerRequest,
    ) -> ExplicitTriggerResult:
        action = str(request.action or "induce_snapshot").strip().lower()
        if action in {"induce_snapshot", "induce", "run"}:
            if not self._ttse_config.evolve_enabled:
                return ExplicitTriggerResult(
                    accepted=False,
                    status="skipped",
                    message="TTSE evolution is disabled",
                )
            snapshot = request.payload.get("snapshot") if isinstance(request.payload, Mapping) else None
            if not isinstance(snapshot, Mapping):
                snapshot = dict(request.payload) if isinstance(request.payload, Mapping) else {}
            if self._manager is not None and request.execution_mode != "pipeline":
                receipt = self._manager.dispatch_silent(
                    self.module_id,
                    lambda: self.induce_from_external_snapshot(snapshot),
                    session_id=request.session_id or None,
                    task_label="explicit_induce",
                )
                return ExplicitTriggerResult(
                    accepted=receipt.accepted,
                    status="accepted" if receipt.accepted else "rejected",
                    message=receipt.reason,
                    data={"task_id": receipt.task_id},
                )
            await self.induce_from_external_snapshot(snapshot)
            return ExplicitTriggerResult(accepted=True, status="completed")

        if action == "dream":
            capabilities = (
                str(request.payload.get("capabilities"))
                if isinstance(request.payload, Mapping) and request.payload.get("capabilities") is not None
                else None
            )
            await self.run_dream(capabilities=capabilities)
            return ExplicitTriggerResult(accepted=True, status="completed")

        if action == "flush":
            await self.flush()
            return ExplicitTriggerResult(accepted=True, status="completed")

        return ExplicitTriggerResult(
            accepted=False,
            status="rejected",
            message=f"Unsupported TTSE explicit trigger action: {action}",
        )

    # ---- Core TTSE induction pipeline (Plan A: native agent_evolving.ttse.*) ----

    async def _safe_run_induction(
        self,
        trajectory: Any,
        snapshot: dict[str, Any],
    ) -> None:
        try:
            await self._run_ttse_induction(trajectory, snapshot=snapshot)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[TTSEEvolutionModule] induction failed: %s", exc)

    async def _run_ttse_induction(
        self,
        trajectory: Any,
        *,
        snapshot: dict[str, Any] | None = None,
    ) -> None:
        payload = snapshot or {}
        messages = payload.get("messages")
        if messages is None:
            messages = (
                trajectory_to_messages(
                    trajectory,
                    fields=DEFAULT_EVOLUTION_MESSAGE_FIELDS,
                    invoke_local=True,
                )
                if trajectory is not None
                else []
            )

        capabilities = payload.get("ttse_capabilities")
        if capabilities is None:
            try:
                capabilities = await render_capabilities(self._agent)
            except Exception as exc:  # noqa: BLE001
                logger.warning("[TTSEEvolutionModule] capability enumeration failed: %s", exc)
                capabilities = ""
        if payload.get("ttse_role_note"):
            capabilities = f"{payload['ttse_role_note']}\n{capabilities}"
        self._last_capabilities = capabilities

        task_query = str(payload.get("ttse_task_query") or "")
        if not task_query:
            task_query = self._last_user_text(messages) or self._last_real_task_query

        dim_scores = payload.get("ttse_dim_scores")
        evidence = build_induce_evidence(
            messages,
            task_query=task_query or "",
            dim_scores=dim_scores if isinstance(dim_scores, dict) else None,
            overall=payload.get("ttse_score"),
            traj_char_budget=self._ttse_config.traj_char_budget,
            language="en",
        )
        if evidence.is_empty:
            logger.debug("[TTSEEvolutionModule] induction skipped: empty conversation/tool evidence")
            return

        logger.info(
            "[TTSEEvolutionModule] starting induction query=%s batch_size=%s has_capabilities=%s",
            (task_query or "")[:80],
            self._ttse_config.batch_size,
            bool(capabilities),
        )

        # Detect runs outside the evolution lock so judge LLM does not block bank access.
        result = await self._success_detector.detect(trajectory, messages, ctx=None, snapshot=payload)
        outcome = result.outcome
        logger.info(
            "[TTSEEvolutionModule] success detect outcome=%s reason=%s score=%s",
            outcome,
            result.reason,
            result.score,
        )
        if outcome == "skip":
            logger.info("[TTSEEvolutionModule] induction skipped: detect outcome=skip (%s)", result.reason)
            return

        evidence_text = evidence.evidence_text
        async with self._evolution_lock:
            self._ttse_store.reload_if_disk_newer()
            if self._ttse_config.batch_size <= 1:
                if outcome == "fail":
                    await self._blame_and_resolve(
                        task_query,
                        evidence_text,
                        capabilities,
                        messages,
                    )
                facts, tips = await induce(
                    llm=self._ttse_llm,
                    model=self._ttse_model,
                    policy=self._ttse_config.induce_llm_policy,
                    task_prompt=task_query,
                    conversation_snippet=evidence.conversation_snippet,
                    tool_call_chain=evidence.tool_call_chain,
                    capabilities=capabilities,
                    existing_facts=self._ttse_store.facts_texts(),
                    existing_tips=self._ttse_store.tips_texts(),
                    outcome=outcome,
                    grader_note=evidence.grader_note,
                )
                added = await self._add_rules(facts, tips)
                if added:
                    logger.info(
                        "[TTSEEvolutionModule] induced %s new rule(s) (outcome=%s); bank stats=%s",
                        added,
                        outcome,
                        self._ttse_store.stats(),
                    )
                if not payload.get("ttse_receipt"):
                    await self._maybe_project_catalog()
                return

            buffered_evidence = evidence_text
            if self._ttse_config.batch_traj_budget and self._ttse_config.batch_traj_budget > 0:
                buffered_evidence = buffered_evidence[: self._ttse_config.batch_traj_budget]
            self._batch_buffer.append(
                {
                    "task_id": payload.get("task_id") or "",
                    "task_prompt": task_query,
                    "conversation_snippet": evidence.conversation_snippet,
                    "tool_call_chain": evidence.tool_call_chain,
                    "grader_note": evidence.grader_note,
                    "outcome": outcome,
                    "_evidence_text": buffered_evidence,
                }
            )
            if outcome == "fail":
                await self._blame_and_retire(task_query, buffered_evidence, messages)
            if len(self._batch_buffer) >= self._ttse_config.batch_size:
                await self._flush_batch(capabilities)

    async def _blame_and_retire(
        self,
        task_query: str,
        evidence_text: str,
        messages: Sequence[Any],
    ) -> None:
        flat = self._ttse_store.snapshot_flat()
        if not flat:
            return
        flat = _consulted_rules(messages, flat)
        if not flat:
            return
        numbered = rules_numbered(flat)
        idx, reason = await blame(
            llm=self._ttse_llm,
            model=self._ttse_model,
            policy=self._ttse_config.induce_llm_policy,
            task_prompt=task_query,
            traj_text=evidence_text,
            rules_numbered=numbered,
            n_rules=len(flat),
        )
        if idx is not None and 1 <= idx <= len(flat):
            text, rtype = flat[idx - 1]
            removed = await self._ttse_store.retire(text, rtype, reason, task_id="")
            if removed:
                logger.info(
                    "[TTSEEvolutionModule] retired %s #%d (%s): %s",
                    rtype,
                    idx,
                    reason[:60],
                    text[:60],
                )
            await self._maybe_project_catalog()

    async def _synthesize_resolving(self, capabilities: str) -> None:
        retired = [
            (str(record.get("text") or ""), str(record.get("rtype") or ""))
            for record in self._ttse_store.retired
            if record.get("text") and record.get("rtype") in ("fact", "tip")
        ]
        if len(retired) < 2:
            return
        new_tip = await synthesize(
            llm=self._ttse_llm,
            model=self._ttse_model,
            policy=self._ttse_config.induce_llm_policy,
            rules_numbered=rules_numbered(retired),
            capabilities=capabilities,
        )
        if new_tip and not await self._llm_same_rule(new_tip, "tip") and await self._ttse_store.add_tip(new_tip):
            logger.info("[TTSEEvolutionModule] synthesized resolving TIP: %s", new_tip[:80])
            await self._classify_added_rules([(new_tip, "tip")])

    async def _blame_and_resolve(
        self,
        task_query: str,
        evidence_text: str,
        capabilities: str,
        messages: Sequence[Any],
    ) -> None:
        await self._blame_and_retire(task_query, evidence_text, messages)
        await self._synthesize_resolving(capabilities)

    async def _llm_same_rule(self, text: str, rtype: str) -> bool:
        records = self._ttse_store.facts_records() if rtype == "fact" else self._ttse_store.tips_records()
        if not records:
            return False
        target = _norm(text)
        if any(_norm(record.get("text", "")) == target for record in records):
            return False
        shown = records[:40]
        try:
            index = await match_duplicate_rule(
                llm=self._ttse_llm,
                model=self._ttse_model,
                policy=self._ttse_config.induce_llm_policy,
                kind=rtype,
                existing=[str(record.get("text") or "") for record in shown],
                new_text=text,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("[TTSEEvolutionModule] dedup judge failed: %s", exc)
            return False
        if index is None:
            return False
        kept = str(shown[index].get("text") or "")
        count = await self._ttse_store.bump_count(rtype, kept)
        return bool(count)

    async def _add_rules(self, facts: list[str], tips: list[str]) -> int:
        added_items: list[tuple[str, str]] = []
        added = 0
        for fact in facts:
            if await self._llm_same_rule(fact, "fact"):
                continue
            if await self._ttse_store.add_fact(fact):
                added += 1
                added_items.append((fact, "fact"))
        for tip in tips:
            if await self._llm_same_rule(tip, "tip"):
                continue
            if await self._ttse_store.add_tip(tip):
                added += 1
                added_items.append((tip, "tip"))
        if added_items:
            await self._classify_added_rules(added_items)
        return added

    async def _classify_added_rules(self, items: list[tuple[str, str]]) -> None:
        try:
            assignments = await classify_rules(
                llm=self._ttse_llm,
                model=self._ttse_model,
                policy=self._ttse_config.induce_llm_policy,
                items=items,
            )
            await self._ttse_store.set_categories(assignments)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[TTSEEvolutionModule] category assignment skipped: %s", exc)

    def _record_needs_category(self, text: str, rtype: str) -> bool:
        store = self._ttse_store.facts if rtype == "fact" else self._ttse_store.tips
        for record in store:
            if record.get("text") == text:
                return "category" not in record
        return True

    async def _maybe_project_catalog(self) -> None:
        try:
            await asyncio.to_thread(project_catalog, self._ttse_store)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[TTSEEvolutionModule] catalog projection skipped: %s", exc)

    async def _flush_batch(self, capabilities: str) -> None:
        if not self._batch_buffer:
            return
        await self._synthesize_resolving(capabilities)
        group = list(self._batch_buffer)
        facts, tips = await induce_batch(
            llm=self._ttse_llm,
            model=self._ttse_model,
            policy=self._ttse_config.induce_llm_policy,
            group=group,
            capabilities=capabilities,
            existing_facts=self._ttse_store.facts_texts(),
            existing_tips=self._ttse_store.tips_texts(),
        )
        await self._add_rules(facts, tips)
        self._batch_buffer.clear()
        await self._maybe_project_catalog()

    async def flush(self) -> None:
        """Force-induce any buffered partial batch under the evolution lock."""
        if not self._batch_buffer:
            return
        async with self._evolution_lock:
            self._ttse_store.reload_if_disk_newer()
            if not self._batch_buffer:
                return
            await self._flush_batch(self._last_capabilities or await render_capabilities(None))

    # ---- Auto-dream (silent bank hygiene) ----

    def _schedule_dream(self, *, manager: Any | None = None) -> None:
        if self._closing or self._dream_in_flight:
            return
        target_manager = manager or self._manager
        if target_manager is None:
            return
        self._dream_in_flight = True

        async def _dream_job() -> None:
            try:
                caps = self._last_capabilities
                if not caps and self._agent is not None:
                    try:
                        caps = await render_capabilities(self._agent)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("[TTSEEvolutionModule] dream capability render failed: %s", exc)
                        caps = ""
                await self.run_dream(capabilities=caps or "")
            finally:
                self._dream_in_flight = False

        receipt = target_manager.dispatch_silent(
            self.module_id,
            _dream_job,
            session_id=None,
            task_label="dream",
        )
        if not receipt.accepted:
            self._dream_in_flight = False

    async def run_dream(self, *, capabilities: str | None = None) -> None:
        """Run Auto-dream under the evolution lock (prune -> merge -> purge)."""
        try:
            caps = capabilities if capabilities is not None else (self._last_capabilities or "")
            names = parse_capability_names_from_text(caps) if caps else set()
            if not names:
                try:
                    names = await list_capability_names(None)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[TTSEEvolutionModule] dream capability fallback failed: %s", exc)
                    names = set()

            async with self._evolution_lock:
                state = load_dream_state(self._ttse_config.resolved_dream_state_path())
                self._ttse_store.reload_if_disk_newer()
                result, _ = await run_dream_pass(
                    self._ttse_store,
                    self._ttse_config,
                    llm=self._ttse_llm,
                    model=self._ttse_model,
                    capabilities=caps or "",
                    capability_names=names,
                    state=state,
                )
                if not result.skipped:
                    self._dream_non_followup_count = 0
                    need_classify = [
                        (text, rtype)
                        for text, rtype in result.added_items
                        if self._record_needs_category(text, rtype)
                    ]
                    if need_classify:
                        await self._classify_added_rules(need_classify)
                    await self._maybe_project_catalog()
        except Exception as exc:  # noqa: BLE001
            logger.warning("[TTSEEvolutionModule] dream failed: %s", exc)

    # ---- Shutdown ----

    async def aclose(
        self,
        *,
        timeout: float = 30.0,
        grace_timeout: float = 5.0,
    ) -> None:
        del grace_timeout
        try:
            if self._batch_buffer and self._ttse_config.evolve_enabled:
                try:
                    if timeout > 0:
                        await asyncio.wait_for(self.flush(), timeout=timeout)
                    else:
                        await self.flush()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[TTSEEvolutionModule] batch flush during close failed: %s", exc)
            self.begin_close()
            flush_meta = getattr(self._ttse_store, "flush_inject_metadata", None)
            if callable(flush_meta):
                try:
                    if timeout > 0:
                        await asyncio.wait_for(flush_meta(), timeout=timeout)
                    else:
                        await flush_meta()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[TTSEEvolutionModule] flush_inject_metadata during close failed: %s", exc)
        finally:
            self._batch_buffer.clear()
            self._review_counts.clear()
            self._skip_review_by_session.clear()
            self._pending_commit_by_session.clear()
            self._invoke_is_followup_by_session.clear()
            self._last_completed_turn_by_session.clear()
            self._last_real_task_query_by_session.clear()
            self._agent = None
            self._manager = None

    # ---- Query extraction helpers ----

    @classmethod
    def _extract_query(cls, ctx: AgentCallbackContext | None) -> str:
        if ctx is None:
            return ""
        inputs = getattr(ctx, "inputs", None)
        query = getattr(inputs, "query", None)
        if isinstance(query, InteractiveInput):
            return ""
        if isinstance(query, str) and query.strip():
            if _is_system_injected_user_text(query):
                return ""
            return query
        retrieval_query = getattr(inputs, "retrieval_query", None)
        if isinstance(retrieval_query, str) and retrieval_query.strip():
            if _is_system_injected_user_text(retrieval_query):
                return ""
            return retrieval_query
        return cls._last_user_text(getattr(inputs, "messages", None))

    @staticmethod
    def _last_user_text(messages: Sequence[Any] | None) -> str:
        if not messages:
            return ""
        for msg in reversed(messages):
            role = msg.get("role") if isinstance(msg, dict) else getattr(msg, "role", None)
            if role != "user":
                continue
            content = msg.get("content") if isinstance(msg, dict) else getattr(msg, "content", "")
            text = str(content or "")
            if text and not _is_system_injected_user_text(text):
                return text
        return ""


__all__ = [
    "TTSE_COMMIT_TOOL_NAME",
    "TTSE_MODULE_ID",
    "TTSEEvolutionModule",
]
