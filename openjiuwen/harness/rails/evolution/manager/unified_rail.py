# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""UnifiedEvolutionRail: single EvolutionRail mount point backed by EvolutionManager."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import replace
import json
import re
from typing import Any

from openjiuwen.agent_evolving.trajectory.model import Trajectory
from openjiuwen.core.common.logging import logger
from openjiuwen.core.session import InteractiveInput
from openjiuwen.core.single_agent.interrupt.state import INTERRUPTION_KEY
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, RunKind, ToolCallInputs
from openjiuwen.harness.prompts.builder import PromptSection
from openjiuwen.harness.prompts.prompt_attachment_manager import PromptAttachmentKind
from openjiuwen.harness.prompts.sections import SectionName
from openjiuwen.harness.rails.evolution.evolution_rail import (
    EvolutionRail,
    EvolutionTriggerPoint,
    _InvokeCapture,
)
from openjiuwen.harness.rails.evolution.manager.manager import EvolutionManager
from openjiuwen.harness.rails.evolution.manager.prompt_builder import (
    UNIFIED_EVOLUTION_FOLLOW_UP_TAG,
)
from openjiuwen.harness.rails.evolution.manager.types import TrajectoryViewKind
from openjiuwen.harness.task_loop.loop_queues import (
    FOLLOW_UP_SOURCE_EVOLUTION_SELF_CHECK,
)

_SKILL_PATH_RE = re.compile(r"[/\\]([^/\\]+)[/\\]SKILL\.md", re.IGNORECASE)
_SKILL_READ_TOOLS = frozenset({"read", "read_file", "read_file_stream"})


def _extract_skill_name_from_tool(tool_name: str, tool_args: Any) -> str | None:
    parsed = tool_args
    if isinstance(tool_args, str):
        try:
            parsed = json.loads(tool_args)
        except Exception:
            parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}

    if tool_name == "skill_tool":
        name = parsed.get("skill_name") or parsed.get("name")
        return str(name).strip() if name else None

    if tool_name in _SKILL_READ_TOOLS:
        path = str(parsed.get("file_path") or parsed.get("path") or "")
        match = _SKILL_PATH_RE.search(path)
        if match:
            return match.group(1).strip() or None
    return None


def _is_tool_result_failure(tool_result: Any) -> bool:
    if tool_result is None:
        return False
    success = getattr(tool_result, "success", None)
    if success is False:
        return True
    if isinstance(tool_result, dict):
        if tool_result.get("success") is False or tool_result.get("ok") is False:
            return True
    error = getattr(tool_result, "error", None)
    return bool(error)


class UnifiedEvolutionRail(EvolutionRail):
    """Single mount-point rail bridging DeepAgent lifecycle hooks to EvolutionManager.

    Owns the single ``TrajectorySpanProcessor`` subscription, feeds increments
    into ``SharedTrajectoryHub`` (maintaining both session and invoke views),
    injects the unified standing routing prompt, routes ``after_tool_call`` to
    registered modules, runs ``UnifiedTriggerGate`` at ``after_task_iteration``
    to enqueue at most one merged fallback follow-up, and ticks maintenance.
    """

    priority = 80

    def __init__(
        self,
        manager: EvolutionManager,
        *,
        max_trajectory_spans: int | None = 200,
    ) -> None:
        super().__init__(
            evolution_trigger=EvolutionTriggerPoint.NONE,
            async_evolution=True,
            trajectory_span_processor=manager.trajectory_span_processor,
            max_trajectory_spans=max_trajectory_spans,
        )
        self._manager = manager
        self._manager.bind_rail(self)
        self._system_prompt_builder: Any | None = None
        self._max_tracked_sessions: int = 256
        self._fallback_enqueued_by_session: OrderedDict[str, bool] = OrderedDict()
        self._iteration_handled_by_session: OrderedDict[str, bool] = OrderedDict()

    def _set_session_flag(self, store: OrderedDict[str, bool], session_id: str, value: bool) -> None:
        key = session_id or "__default__"
        store[key] = value
        store.move_to_end(key)
        while len(store) > self._max_tracked_sessions:
            store.popitem(last=False)

    def evict_session(self, session_id: str) -> None:
        """Drop per-session invoke flags for an evicted session."""
        if not session_id:
            return
        self._fallback_enqueued_by_session.pop(session_id, None)
        self._iteration_handled_by_session.pop(session_id, None)

    def set_sys_operation(self, sys_operation: Any) -> None:
        """Propagate SysOperation to base EvolutionRail and all registered modules."""
        super().set_sys_operation(sys_operation)
        self._manager.set_sys_operation(sys_operation)

    @property
    def manager(self) -> EvolutionManager:
        """Return the backing EvolutionManager."""
        return self._manager

    @property
    def auto_save(self) -> bool:
        return self._manager.auto_save

    @auto_save.setter
    def auto_save(self, value: bool) -> None:
        self._manager.set_auto_save(value, defer_if_pending=False)

    def resolve_active_capture(
        self,
        *,
        ctx: AgentCallbackContext | None = None,
        session_id: str | None = None,
        member_id: str | None = None,
        team_id: str | None = None,
        fallback_single: bool = False,
    ) -> _InvokeCapture | None:
        """Expose active capture resolution for modules needing frozen trajectories."""
        capture = self._current_capture()
        if capture is not None and (session_id is None or capture.session_id == session_id):
            return capture
        resolved = self._resolve_capture(
            ctx=ctx,
            session_id=session_id,
            member_id=member_id,
            team_id=team_id,
        )
        if resolved is not None:
            return resolved
        if fallback_single:
            with self._subscription_lock:
                captures = list(self._active_captures.values())
            if len(captures) == 1:
                return captures[0]
        return None

    def has_active_captures(self) -> bool:
        """Return True when at least one invoke trajectory capture is currently active."""
        with self._subscription_lock:
            return bool(self._active_captures)

    # ---- Rail lifecycle ----

    def init(self, agent: Any) -> None:
        super().init(agent)
        self._system_prompt_builder = getattr(agent, "system_prompt_builder", None)
        self._manager.attach_agent(agent)

    def uninit(self, agent: Any) -> None:
        try:
            self._manager.detach_agent(agent)
        finally:
            self._fallback_enqueued_by_session.clear()
            self._iteration_handled_by_session.clear()
            self._system_prompt_builder = None
            super().uninit(agent)

    # ---- Dual-view increment hook ----

    def _merge_clean_increment(
        self,
        capture: _InvokeCapture,
        increment: Trajectory,
    ) -> Trajectory:
        # Store strictly in SharedTrajectoryHub (SESSION_WINDOW + INVOKE_LOCAL)
        # without duplicating a third copy in EvolutionRail._scope_windows.
        session_traj, _ = self._manager.trajectory_hub.merge_increment(
            capture.scope_key,
            increment,
            self._scope_metadata(capture),
        )
        return session_traj

    def _project_window(self, capture: _InvokeCapture) -> Trajectory | None:
        """Read the current clean SESSION_WINDOW directly from SharedTrajectoryHub."""
        return self._manager.trajectory_hub.get_view(
            capture.scope_key,
            TrajectoryViewKind.SESSION_WINDOW,
            metadata=self._scope_metadata(capture),
        )

    def get_trajectory(
        self,
        *,
        session_id: str,
        member_id: str | None = None,
        team_id: str | None = None,
    ) -> Trajectory | None:
        """Read the session trajectory directly from SharedTrajectoryHub."""
        scope_key = self._scope_key(
            session_id=str(session_id),
            member_id=member_id,
            team_id=team_id,
        )
        return self._manager.trajectory_hub.get_view(scope_key, TrajectoryViewKind.SESSION_WINDOW)

    # ---- Model call injection ----

    def _resolve_runtime_language(self, ctx: AgentCallbackContext, builder: Any | None = None) -> str:
        resolved_builder = builder if builder is not None else self._get_prompt_builder(ctx)
        return str(getattr(resolved_builder, "language", "") or self._manager.language)

    async def before_model_call(self, ctx: AgentCallbackContext) -> None:
        builder = self._get_prompt_builder(ctx)
        if builder is None:
            return

        language = self._resolve_runtime_language(ctx, builder)
        cn_profiles = self._manager.registry.get_routing_profiles("cn")
        en_profiles = self._manager.registry.get_routing_profiles("en")
        section = self._manager.prompt_builder.build_routing_section(
            en_profiles if str(language).lower().startswith("en") else cn_profiles,
            language=language,
            cn_profiles=cn_profiles,
            en_profiles=en_profiles,
        )
        if section is not None:
            builder.add_section(section)
        else:
            builder.remove_section(SectionName.UNIFIED_EVOLUTION_ROUTING)

        for module in self._manager.list_modules():
            active_sections: set[str] = set()
            if module.enabled:
                for contribution in module.get_prompt_contributions(ctx, language):
                    builder.add_section(
                        PromptSection(
                            name=contribution.section_name,
                            content=dict(contribution.content),
                            priority=contribution.priority,
                        )
                    )
                    active_sections.add(contribution.section_name)
                    self._manager.registry.record_module_prompt_section(
                        module.module_id,
                        contribution.section_name,
                    )
            for old_section in self._manager.registry.get_module_prompt_sections(module.module_id):
                if old_section not in active_sections:
                    builder.remove_section(old_section)
                    self._manager.registry.forget_module_prompt_section(
                        module.module_id,
                        old_section,
                    )

        await self._sync_history_attachments(ctx, language=language)

    async def _sync_history_attachments(
        self,
        ctx: AgentCallbackContext,
        *,
        language: str,
    ) -> None:
        """Sync module-declared HistoryAttachmentContributions with prompt_attachment_manager."""
        agent = getattr(ctx, "agent", None) or self._manager.attached_agent
        attachment_manager = getattr(agent, "prompt_attachment_manager", None) if agent is not None else None
        if attachment_manager is None:
            return
        session_id = self._resolve_session_id(ctx)
        if not session_id:
            return

        add_section = getattr(attachment_manager, "add_section", None)
        clear_section = getattr(attachment_manager, "clear_section", None)

        for module in self._manager.list_modules():
            contributions = list(module.get_history_attachments(ctx, language)) if module.enabled else []
            active_sections: set[str] = set()
            for item in contributions:
                section = item.section
                if not section:
                    continue
                if not item.content:
                    if callable(clear_section):
                        try:
                            await clear_section(session_id=session_id, section=section)
                        except Exception as exc:  # noqa: BLE001
                            logger.debug(
                                "[UnifiedEvolutionRail] clear empty attachment failed module=%s section=%s: %s",
                                module.module_id,
                                section,
                                exc,
                            )
                    self._manager.registry.forget_module_history_attachment(
                        module.module_id, session_id, section
                    )
                    continue
                if callable(add_section):
                    try:
                        await add_section(
                            session_id=session_id,
                            section=section,
                            content=item.content,
                            kind=PromptAttachmentKind.TEXT,
                            source=item.source or f"evolution:{module.module_id}",
                            priority=item.priority,
                            content_kind=item.content_kind,
                        )
                        active_sections.add(section)
                        self._manager.registry.record_module_history_attachment(
                            module.module_id, session_id, section
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "[UnifiedEvolutionRail] add history attachment failed module=%s section=%s: %s",
                            module.module_id,
                            section,
                            exc,
                        )

            # Clear any previously tracked sections for this session that the module stopped emitting.
            previously_tracked = self._manager.registry.get_module_history_attachments(
                module.module_id, session_id=session_id
            )
            for sid, old_section in previously_tracked:
                if old_section in active_sections:
                    continue
                if callable(clear_section):
                    try:
                        await clear_section(session_id=sid, section=old_section)
                    except Exception as exc:  # noqa: BLE001
                        logger.debug(
                            "[UnifiedEvolutionRail] clear stale attachment failed module=%s section=%s: %s",
                            module.module_id,
                            old_section,
                            exc,
                        )
                self._manager.registry.forget_module_history_attachment(
                    module.module_id, sid, old_section
                )

    # ---- Invoke & tool hooks ----

    @staticmethod
    def _is_interrupt_resume_query(raw_query: Any) -> bool:
        if isinstance(raw_query, InteractiveInput):
            return True
        if isinstance(raw_query, str):
            stripped = raw_query.strip()
            return (
                stripped.startswith("user_inputs=")
                and ("raw_inputs=" in stripped or "interrupt_answers=" in stripped)
            )
        return False

    @staticmethod
    def _is_internal_evolution_followup_ctx(ctx: AgentCallbackContext) -> bool:
        inputs = getattr(ctx, "inputs", None)
        if bool(getattr(inputs, "is_follow_up", False)):
            return True
        raw_query = getattr(inputs, "query", None)
        if isinstance(raw_query, str) and UNIFIED_EVOLUTION_FOLLOW_UP_TAG in raw_query:
            return True
        return False

    async def _on_before_invoke(self, ctx: AgentCallbackContext) -> None:
        capture = self._resolve_capture(ctx=ctx)
        session_id = capture.session_id if capture is not None else self._resolve_session_id(ctx)
        self._set_session_flag(self._fallback_enqueued_by_session, session_id, False)
        self._set_session_flag(self._iteration_handled_by_session, session_id, False)
        is_interrupt_resume = self._is_interrupt_resume_query(
            getattr(getattr(ctx, "inputs", None), "query", None),
        )
        is_evolution_followup = self._is_internal_evolution_followup_ctx(ctx)
        if capture is not None:
            capture.background = self._is_background_run(ctx)
            # Preserve the preceding user turn's INVOKE_LOCAL window across HITL
            # interrupt resumes AND internal evolution self-check follow-up rounds
            # so silent modules (e.g. TTSE commit_ttse_induction) inspect the full
            # user task trace instead of an empty follow-up window.
            if not is_interrupt_resume and not is_evolution_followup:
                self._manager.trajectory_hub.on_before_invoke(
                    capture.scope_key,
                    session_id=capture.session_id,
                )
        for module in self._manager.list_modules(enabled_only=True):
            try:
                await module.on_before_invoke(ctx)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "[UnifiedEvolutionRail] on_before_invoke failed for module=%s: %s",
                    module.module_id,
                    exc,
                    exc_info=True,
                )

    async def _on_after_tool_call(
        self,
        ctx: AgentCallbackContext,
        trajectory: Trajectory | None,
    ) -> None:
        inputs = ctx.inputs
        if not isinstance(inputs, ToolCallInputs):
            return
        tool_name = str(getattr(inputs, "tool_name", "") or "")
        # ProgressiveToolRail wraps deferred tools in `tool_call(name=..., args=...)`
        # and fires AFTER_TOOL_CALL for both the inner real tool and outer wrapper.
        # Skip the pass-through wrapper to avoid double-counting tool metrics/hooks.
        if tool_name == "tool_call":
            return
        tool_args = getattr(inputs, "tool_args", None)
        tool_result = getattr(inputs, "tool_result", None)

        capture = self._resolve_capture(ctx=ctx)
        if capture is not None:
            self._manager.trajectory_hub.record_tool_event(
                session_id=capture.session_id,
                tool_name=tool_name,
                failed=_is_tool_result_failure(tool_result),
                skill_name=_extract_skill_name_from_tool(tool_name, tool_args),
            )

        for module in self._manager.list_modules(enabled_only=True):
            try:
                await module.on_after_tool_call(
                    ctx,
                    tool_name=tool_name,
                    tool_args=tool_args,
                    tool_result=tool_result,
                    trajectory=trajectory,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "[UnifiedEvolutionRail] on_after_tool_call failed for module=%s: %s",
                    module.module_id,
                    exc,
                    exc_info=True,
                )

    async def _on_after_task_iteration(
        self,
        ctx: AgentCallbackContext,
        trajectory: Trajectory | None,
    ) -> None:
        capture = self._resolve_capture(ctx=ctx)
        if capture is None:
            session_id = self._resolve_session_id(ctx)
            scope_key = ("agent", session_id, "")
        else:
            session_id = capture.session_id
            scope_key = capture.scope_key
        self._set_session_flag(self._iteration_handled_by_session, session_id, True)
        if self._is_interrupted_turn(ctx):
            logger.info(
                "[UnifiedEvolutionRail] turn skipped (interrupted): session_id=%s",
                session_id,
            )
            return

        await self._finalize_turn_and_gate(
            ctx,
            trajectory,
            scope_key=scope_key,
            session_id=session_id,
            is_after_invoke_fallback=False,
        )

    async def _on_after_invoke(
        self,
        ctx: AgentCallbackContext,
        trajectory: Trajectory | None,
    ) -> None:
        """Fallback turn/gate/maintenance path when task iterations did not run (e.g. interrupt resume)."""
        capture = self._resolve_capture(ctx=ctx)
        if capture is None:
            session_id = self._resolve_session_id(ctx)
            scope_key = ("agent", session_id, "")
        else:
            session_id = capture.session_id
            scope_key = capture.scope_key
        if self._iteration_handled_by_session.get(session_id or "__default__", False) or self._is_interrupted_turn(ctx):
            return

        await self._finalize_turn_and_gate(
            ctx,
            trajectory,
            scope_key=scope_key,
            session_id=session_id,
            is_after_invoke_fallback=True,
        )

    async def _finalize_turn_and_gate(
        self,
        ctx: AgentCallbackContext,
        trajectory: Trajectory | None,
        *,
        scope_key: tuple[str, ...],
        session_id: str,
        is_after_invoke_fallback: bool,
    ) -> None:
        session_traj = trajectory or self._manager.trajectory_hub.get_view(
            scope_key, TrajectoryViewKind.SESSION_WINDOW
        )
        invoke_traj = self._manager.trajectory_hub.get_view(
            scope_key, TrajectoryViewKind.INVOKE_LOCAL
        )
        summary = self._manager.trajectory_hub.extract_turn_summary(
            ctx,
            scope_key=scope_key,
            session_id=session_id,
            session_trajectory=session_traj,
            invoke_trajectory=invoke_traj,
        )

        enabled_modules = self._manager.list_modules(enabled_only=True)
        for module in enabled_modules:
            try:
                await module.on_turn_completed(summary)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "[UnifiedEvolutionRail] on_turn_completed failed for module=%s: %s",
                    module.module_id,
                    exc,
                    exc_info=True,
                )

        # Refresh silent_dispatched_modules in case on_turn_completed (e.g. TTSE
        # trigger_mode='invoke') dispatched silent work during turn completion.
        refreshed_dispatched = self._manager.trajectory_hub.get_invoke_silent_dispatched(session_id)
        if refreshed_dispatched != summary.silent_dispatched_modules:
            summary = replace(summary, silent_dispatched_modules=refreshed_dispatched)

        decision = self._manager.trigger_gate.evaluate(summary, enabled_modules)
        if decision.should_trigger and not self._fallback_enqueued_by_session.get(
            session_id or "__default__",
            False,
        ):
            enqueued = self._enqueue_unified_fallback_follow_up(
                ctx,
                session_id=session_id,
                reasons=decision.reasons,
                warn_if_missing_controller=not is_after_invoke_fallback,
            )
            if enqueued:
                self._manager.notify_check_completed(
                    session_id,
                    turn_index=summary.turn_index,
                    triggered_fallback=True,
                )
        elif decision.handled_module_ids:
            self._manager.notify_check_completed(
                session_id,
                turn_index=summary.turn_index,
                triggered_fallback=False,
                module_ids=decision.handled_module_ids,
            )
            logger.info(
                "[UnifiedEvolutionRail] fallback follow-up skipped (%s): session_id=%s "
                "turn=%d since_check=%d invoke_tools=%d handled_modules=%s via=%s",
                decision.skipped_reason,
                session_id,
                summary.turn_index,
                summary.turns_since_last_check,
                summary.invoke_tool_calls,
                ",".join(decision.handled_module_ids),
                "after_invoke" if is_after_invoke_fallback else "after_task_iteration",
            )
        elif not decision.should_trigger:
            logger.info(
                "[UnifiedEvolutionRail] fallback follow-up not triggered (%s): session_id=%s "
                "turn=%d since_check=%d invoke_tools=%d via=%s",
                decision.skipped_reason or "no_trigger_signal",
                session_id,
                summary.turn_index,
                summary.turns_since_last_check,
                summary.invoke_tool_calls,
                "after_invoke" if is_after_invoke_fallback else "after_task_iteration",
            )

        if not summary.is_follow_up and summary.run_kind not in {"background", "heartbeat", "cron"}:
            await self._manager.notify_maintenance_tick(
                summary,
                session=getattr(ctx, "session", None),
            )

    @staticmethod
    def _is_background_run(ctx: AgentCallbackContext) -> bool:
        """Return True when the current invoke is a heartbeat/cron background run."""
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

    @staticmethod
    def _is_interrupted_turn(ctx: AgentCallbackContext) -> bool:
        """Return True when the current turn paused on a user/approval interrupt."""
        inputs = getattr(ctx, "inputs", None)
        result = getattr(inputs, "result", None)
        if isinstance(result, Mapping) and str(result.get("result_type") or "").lower() == "interrupt":
            return True
        session = getattr(ctx, "session", None)
        get_state = getattr(session, "get_state", None)
        if callable(get_state):
            try:
                if get_state(INTERRUPTION_KEY) is not None:
                    return True
            except Exception:
                logger.debug(
                    "[UnifiedEvolutionRail] failed to inspect session interruption state",
                    exc_info=True,
                )
        return False

    @staticmethod
    def _resolve_session_id(ctx: AgentCallbackContext) -> str:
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

    def _enqueue_unified_fallback_follow_up(
        self,
        ctx: AgentCallbackContext,
        *,
        session_id: str,
        reasons: tuple[str, ...],
        warn_if_missing_controller: bool = True,
    ) -> bool:
        agent = getattr(ctx, "agent", None)
        controller = getattr(agent, "_loop_controller", None)
        if controller is None:
            log_fn = logger.warning if warn_if_missing_controller else logger.debug
            log_fn(
                "[UnifiedEvolutionRail] fallback follow-up dropped: no TaskLoopController (session_id=%s)",
                session_id,
            )
            return False

        language = self._resolve_runtime_language(ctx)
        profiles = self._manager.registry.get_routing_profiles(language)
        if not profiles:
            return False
        prompt = self._manager.prompt_builder.build_fallback_follow_up(
            profiles,
            language=language,
        )
        try:
            controller.enqueue_follow_up(
                prompt,
                source=FOLLOW_UP_SOURCE_EVOLUTION_SELF_CHECK,
            )
        except TypeError:
            controller.enqueue_follow_up(prompt)
        self._set_session_flag(self._fallback_enqueued_by_session, session_id, True)
        logger.info(
            "[UnifiedEvolutionRail] unified fallback follow-up enqueued: session_id=%s reasons=%s",
            session_id,
            ",".join(reasons),
        )
        return True

    def _get_prompt_builder(self, ctx: AgentCallbackContext) -> Any | None:
        builder = getattr(getattr(ctx, "inputs", None), "system_prompt_builder", None)
        if builder is None:
            builder = self._system_prompt_builder or getattr(getattr(ctx, "agent", None), "system_prompt_builder", None)
        return builder

    async def cleanup_background_tasks(self) -> None:
        """Drain background tasks through the owning EvolutionManager."""
        await self._manager.aclose()


__all__ = ["UnifiedEvolutionRail"]
