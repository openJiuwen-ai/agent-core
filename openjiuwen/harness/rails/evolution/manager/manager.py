# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""EvolutionManager: unified facade orchestrating online evolution modules."""

from __future__ import annotations

import weakref
from typing import Any, Awaitable, Callable, Mapping

from openjiuwen.agent_evolving.trajectory.processor import TrajectorySpanProcessor
from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.llm.model import Model
from openjiuwen.core.single_agent.interrupt.state import (
    INTERRUPTION_KEY,
    pending_interrupts,
)
from openjiuwen.harness.prompts.sections import SectionName
from openjiuwen.harness.rails.evolution.evolution_interrupt_rail import (
    EVOLUTION_APPROVAL_INTERRUPT_KIND,
    EvolutionInterruptRail,
)
from openjiuwen.harness.rails.evolution.manager.module import EvolutionModule
from openjiuwen.harness.rails.evolution.manager.prompt_builder import EvolutionPromptBuilder
from openjiuwen.harness.rails.evolution.manager.registry import EvolutionRegistry
from openjiuwen.harness.rails.evolution.manager.runner import SilentTaskRunner
from openjiuwen.harness.rails.evolution.manager.trajectory_hub import SharedTrajectoryHub
from openjiuwen.harness.rails.evolution.manager.trigger_gate import (
    TriggerGateStrategy,
    UnifiedTriggerGate,
)
from openjiuwen.harness.rails.evolution.manager.types import (
    DispatchReceipt,
    ExplicitTriggerRequest,
    ExplicitTriggerResult,
    FrozenTrajectorySnapshot,
    MaintenanceContext,
    TrajectoryViewKind,
    TurnSignalSummary,
)


def _has_pending_loop_interrupts(agent: Any, *, kind: Any | None = None) -> bool:
    """Detect whether ``agent.loop_session`` holds any pending tool interrupts."""
    loop_session = getattr(agent, "loop_session", None)
    get_state = getattr(loop_session, "get_state", None)
    if not callable(get_state):
        return False
    try:
        pending = pending_interrupts(get_state(INTERRUPTION_KEY))
    except Exception:  # noqa: BLE001 - state inspection must never break language/config updates
        logger.debug("[EvolutionManager] failed to inspect loop interrupt state", exc_info=True)
        return False
    if kind is None:
        return bool(pending)
    return any(getattr(item, "kind", None) == kind for item in pending)


def _has_pending_interrupt_state(agent: Any) -> bool:
    """Detect whether the agent currently holds any paused tool interrupt."""
    if agent is None:
        return False
    if _has_pending_loop_interrupts(agent):
        return True
    checkpointer = getattr(agent, "checkpointer", None)
    if checkpointer is None:
        return False
    for attr in ("_interrupt_states", "interrupt_states"):
        states = getattr(checkpointer, attr, None)
        if isinstance(states, Mapping) and any(states.values()):
            return True
    return False


def _has_pending_evolution_approval_state(agent: Any) -> bool:
    """Detect whether the agent currently holds a paused evolution approval interrupt."""
    if agent is None:
        return False
    if _has_pending_loop_interrupts(agent, kind=EVOLUTION_APPROVAL_INTERRUPT_KIND):
        return True
    checkpointer = getattr(agent, "checkpointer", None)
    if checkpointer is None:
        return False
    for attr in ("_interrupt_states", "interrupt_states"):
        states = getattr(checkpointer, attr, None)
        if isinstance(states, Mapping):
            for entry in states.values():
                if _entry_has_evolution_interrupt(entry):
                    return True
    return False


def _entry_has_evolution_interrupt(entry: Any) -> bool:
    if entry is None:
        return False
    if getattr(entry, "interrupt_kind", None) == EVOLUTION_APPROVAL_INTERRUPT_KIND:
        return True
    metadata = getattr(entry, "metadata", None)
    if isinstance(metadata, Mapping) and metadata.get("evolution_approval") is True:
        return True
    if isinstance(entry, Mapping):
        if entry.get("interrupt_kind") == EVOLUTION_APPROVAL_INTERRUPT_KIND:
            return True
        if entry.get("evolution_approval") is True:
            return True
        return any(_entry_has_evolution_interrupt(val) for val in entry.values())
    if isinstance(entry, (list, tuple, set)):
        return any(_entry_has_evolution_interrupt(val) for val in entry)
    return False


class EvolutionManager:
    """Unified online evolution manager coordinating modules, trajectory, gate, and runner."""

    def __init__(
        self,
        *,
        trajectory_span_processor: TrajectorySpanProcessor,
        language: str = "cn",
        auto_save: bool = False,
        trigger_strategy: TriggerGateStrategy | None = None,
        global_max_concurrent: int = 2,
        default_task_timeout: float = 300.0,
        max_trajectory_spans: int | None = 200,
        interrupt_rail: EvolutionInterruptRail | None = None,
    ) -> None:
        self._trajectory_span_processor = trajectory_span_processor
        self._language = str(language or "cn")
        self._language_sync_pending = False
        self._auto_save = bool(auto_save)
        self._auto_save_deferred = False
        self._sys_operation: Any | None = None
        self._agent: Any | None = None
        self._last_agent_ref: weakref.ReferenceType[Any] | None = None
        self._rail: Any | None = None

        self._interrupt_rail = interrupt_rail or EvolutionInterruptRail(
            auto_save=self._auto_save,
            language=self._language,
            specs=(),
        )
        self._registry = EvolutionRegistry(
            interrupt_rail=self._interrupt_rail,
            language=self._language,
        )
        self._trajectory_hub = SharedTrajectoryHub(
            max_trajectory_spans=max_trajectory_spans,
            on_evict=self._on_hub_session_evicted,
        )
        self._trigger_gate = UnifiedTriggerGate(strategy=trigger_strategy)
        self._runner = SilentTaskRunner(
            trajectory_span_processor=trajectory_span_processor,
            global_max_concurrent=global_max_concurrent,
            default_timeout=default_task_timeout,
        )
        self._prompt_builder = EvolutionPromptBuilder()

    @property
    def trajectory_span_processor(self) -> TrajectorySpanProcessor:
        return self._trajectory_span_processor

    @property
    def registry(self) -> EvolutionRegistry:
        return self._registry

    @property
    def trajectory_hub(self) -> SharedTrajectoryHub:
        return self._trajectory_hub

    @property
    def trigger_gate(self) -> UnifiedTriggerGate:
        return self._trigger_gate

    @property
    def runner(self) -> SilentTaskRunner:
        return self._runner

    @property
    def interrupt_rail(self) -> EvolutionInterruptRail:
        return self._interrupt_rail

    @property
    def prompt_builder(self) -> EvolutionPromptBuilder:
        return self._prompt_builder

    @property
    def language(self) -> str:
        return self._language

    @property
    def language_sync_pending(self) -> bool:
        """Whether runtime binding re-sync was deferred while an interrupt replay was pending."""
        return self._language_sync_pending

    @property
    def auto_save(self) -> bool:
        return self._auto_save

    @property
    def auto_save_deferred(self) -> bool:
        """Whether auto_save=True is deferred while an approval replay is in progress."""
        return self._auto_save_deferred

    @property
    def attached_agent(self) -> Any | None:
        return self._agent

    @property
    def silent_tool_names(self) -> set[str]:
        """Return currently registered internal-silent dispatch tool names for host suppression."""
        return self._registry.get_silent_tool_names()

    def bind_rail(self, rail: Any) -> None:
        """Store back-reference to the owning UnifiedEvolutionRail."""
        self._rail = rail

    # ---- Hot-pluggable module lifecycle ----

    def register_module(self, module: EvolutionModule) -> None:
        """Register or replace an EvolutionModule with immediate runtime sync."""
        existing = self._registry.get(module.module_id)
        if existing is not None and existing is not module:
            begin_close = getattr(existing, "begin_close", None)
            if callable(begin_close):
                begin_close()
        self._runner.configure_module_limit(module.module_id, module.max_concurrent_tasks)
        self._runner.reopen_module(module.module_id)
        module.on_language_update(self._language)
        module.on_auto_save_update(self._auto_save)
        if self._sys_operation is not None:
            module.on_sys_operation_update(self._sys_operation)
        self._registry.register(module, manager=self, agent=self._agent)

    async def unregister_module(
        self,
        module_id: str,
        *,
        drain_timeout: float = 30.0,
        grace_timeout: float = 5.0,
    ) -> bool:
        """Hot-unregister one module, draining only its own background tasks safely."""
        module = self._registry.get(module_id)
        if module is None:
            return False
        begin_close = getattr(module, "begin_close", None)
        if callable(begin_close):
            begin_close()
        # Drain before detaching/removing from registry so a TimeoutError retains
        # the module registration for retry or manager.aclose() instead of orphaning it.
        await self._runner.aclose_module(
            module_id,
            timeout=drain_timeout,
            grace_timeout=grace_timeout,
        )
        await self._registry.clear_module_history_attachments(module_id, self._agent)
        self._registry.unregister(module_id, manager=self, agent=self._agent)
        await module.aclose(timeout=drain_timeout, grace_timeout=grace_timeout)
        if not self._registry.list_modules(enabled_only=True) and self._agent is not None:
            prompt_builder = getattr(self._agent, "system_prompt_builder", None)
            if prompt_builder is not None:
                prompt_builder.remove_section(SectionName.UNIFIED_EVOLUTION_ROUTING)
        return True

    def get_module(self, module_id: str) -> EvolutionModule | None:
        return self._registry.get(module_id)

    def list_modules(self, *, enabled_only: bool = False) -> list[EvolutionModule]:
        return self._registry.list_modules(enabled_only=enabled_only)

    # ---- Agent binding and hot-reload recovery ----

    def attach_agent(self, agent: Any) -> None:
        """Bind all registered modules to an agent instance."""
        self._agent = agent
        try:
            self._last_agent_ref = weakref.ref(agent) if agent is not None else None
        except TypeError:
            self._last_agent_ref = None
        self._registry.bind_all_to_agent(manager=self, agent=agent)

    def detach_agent(self, agent: Any) -> None:
        """Unbind all module tools, subagents, and prompt sections from an agent."""
        self._registry.unbind_all_from_agent(manager=self, agent=agent)
        prompt_builder = getattr(agent, "system_prompt_builder", None)
        if prompt_builder is not None:
            prompt_builder.remove_section(SectionName.UNIFIED_EVOLUTION_ROUTING)
        if self._agent is agent:
            try:
                self._last_agent_ref = weakref.ref(agent)
            except TypeError:
                self._last_agent_ref = None
            self._agent = None

    def _on_hub_session_evicted(self, session_id: str) -> None:
        """Cascade SharedTrajectoryHub LRU eviction to registry, rail, and modules."""
        if not session_id:
            return
        self._registry.evict_session(session_id)
        rail_evict = getattr(self._rail, "evict_session", None)
        if callable(rail_evict):
            rail_evict(session_id)
        for module in self._registry.list_modules():
            evict_fn = getattr(module, "evict_session", None)
            if callable(evict_fn):
                evict_fn(session_id)

    def evict_session(self, session_id: str) -> None:
        """Release all per-session state across hub, rail, registry, and registered modules."""
        if not session_id:
            return
        self._trajectory_hub.evict_session(session_id)
        self._registry.evict_session(session_id)
        rail_evict = getattr(self._rail, "evict_session", None)
        if callable(rail_evict):
            rail_evict(session_id)
        for module in self._registry.list_modules():
            evict_fn = getattr(module, "evict_session", None)
            if callable(evict_fn):
                evict_fn(session_id)

    def sync_after_reload(self, agent: Any | None = None) -> None:
        """Restore all module subagents, tools, and interrupt specs after DeepAgent reload."""
        target = agent or self._agent
        if target is None:
            return
        self._agent = target
        self._language_sync_pending = False
        self._registry.sync_after_reload(manager=self, agent=target)

    # ---- Runtime hot updates ----

    def update_llm(self, llm: Model, model: str) -> None:
        """Propagate LLM/model hot updates to all registered modules."""
        for module in self._registry.list_modules():
            module.on_model_update(llm, model)

    def set_approval_language(self, language: str) -> None:
        """Update only the user-facing approval card language without rebinding tools."""
        self._interrupt_rail.language = str(language or self._language)

    @staticmethod
    def _should_defer_binding_sync(
        target: Any,
        pending_checker: Callable[[Any], bool] | None = None,
    ) -> bool:
        if getattr(target, "is_invoke_active", False) is True:
            return True
        if callable(pending_checker) and pending_checker(target):
            return True
        return _has_pending_interrupt_state(target)

    def update_language(
        self,
        language: str,
        *,
        agent: Any | None = None,
        defer_if_pending: bool = True,
        pending_checker: Callable[[Any], bool] | None = None,
        sync_interrupt_rail: bool = True,
    ) -> bool:
        """Propagate language updates to registry, interrupt rail, modules, and runtime bindings.

        When an interrupt replay is pending or active, defers ``sync_after_reload``
        so re-registering localized tool schemas does not invalidate deferred tool
        fingerprints (such as ``ProgressiveToolRail``) mid-resume.
        """
        resolved = str(language or "cn")
        changed = resolved != self._language
        self._language = resolved
        self._registry.language = resolved
        if sync_interrupt_rail:
            self._interrupt_rail.language = resolved
        for module in self._registry.list_modules():
            module.on_language_update(resolved)

        needs_sync = changed or self._language_sync_pending
        target = agent or self._agent
        if not needs_sync or target is None:
            return True

        if defer_if_pending and self._should_defer_binding_sync(target, pending_checker):
            self._language_sync_pending = True
            return False

        self._language_sync_pending = False
        self._registry.sync_after_reload(manager=self, agent=target)
        return True

    def set_auto_save(
        self,
        auto_save: bool,
        *,
        agent: Any | None = None,
        defer_if_pending: bool = True,
        pending_checker: Callable[[Any], bool] | None = None,
    ) -> bool:
        """Sync auto_save across interrupt rail and modules, preserving replay protection."""
        requested = bool(auto_save)
        target = agent or self._agent
        self._auto_save_deferred = False

        if requested and defer_if_pending and target is not None:
            replay_requires_approval = (
                not self._interrupt_rail.auto_save
                and getattr(target, "is_invoke_active", False) is True
            )
            has_pending = (
                bool(pending_checker(target))
                if callable(pending_checker)
                else _has_pending_evolution_approval_state(target)
            )
            if replay_requires_approval or has_pending:
                self._auto_save_deferred = True
                requested = False

        self._auto_save = requested
        self._interrupt_rail.auto_save = requested
        for module in self._registry.list_modules():
            module.on_auto_save_update(requested)
        return requested

    def set_sys_operation(self, sys_operation: Any) -> None:
        """Propagate SysOperation updates to all registered modules."""
        self._sys_operation = sys_operation
        for module in self._registry.list_modules():
            module.on_sys_operation_update(sys_operation)

    def notify_check_completed(
        self,
        session_id: str,
        *,
        turn_index: int | None = None,
        triggered_fallback: bool = False,
        module_ids: tuple[str, ...] | set[str] | list[str] | None = None,
    ) -> None:
        """Record check completion on the hub and reset periodic counters for covered modules."""
        enabled_modules = self._registry.list_modules(enabled_only=True)
        if module_ids is None:
            self._trajectory_hub.mark_check_completed(session_id, turn_index=turn_index)
            for module in enabled_modules:
                module.on_check_completed(session_id, triggered_fallback=triggered_fallback)
            return

        target_ids = set(module_ids)
        if not target_ids:
            return
        for module in enabled_modules:
            if module.module_id in target_ids:
                module.on_check_completed(session_id, triggered_fallback=triggered_fallback)
        enabled_ids = {module.module_id for module in enabled_modules}
        if enabled_ids and enabled_ids.issubset(target_ids):
            self._trajectory_hub.mark_check_completed(session_id, turn_index=turn_index)

    def update_module_config(self, module_id: str, config: Mapping[str, Any]) -> bool:
        """Forward module-specific runtime config update to one registered module."""
        module = self._registry.get(module_id)
        if module is None:
            return False
        module.on_config_update(config)
        return True

    # ---- Trajectory & silent dispatch APIs ----

    def get_active_capture(
        self,
        *,
        ctx: Any | None = None,
        session_id: str | None = None,
        member_id: str | None = None,
        team_id: str | None = None,
        fallback_single: bool = False,
    ) -> Any:
        """Return the active invoke capture from UnifiedEvolutionRail when available."""
        if self._rail is None:
            return None
        resolver = getattr(self._rail, "resolve_active_capture", None)
        if callable(resolver):
            return resolver(
                ctx=ctx,
                session_id=session_id,
                member_id=member_id,
                team_id=team_id,
                fallback_single=fallback_single,
            )
        return None

    def freeze_snapshot(
        self,
        *,
        scope_key: tuple[str, ...],
        session_id: str,
        view_kind: TrajectoryViewKind = TrajectoryViewKind.INVOKE_LOCAL,
        extra: Mapping[str, Any] | None = None,
    ) -> FrozenTrajectorySnapshot | None:
        """Freeze an immutable trajectory snapshot from SharedTrajectoryHub."""
        return self._trajectory_hub.freeze_snapshot(
            scope_key,
            session_id=session_id,
            view_kind=view_kind,
            extra=extra,
        )

    def mark_silent_dispatched(self, session_id: str, module_id: str) -> None:
        """Record that a SILENT_EXECUTE module was dispatched during the active turn."""
        self._trajectory_hub.mark_silent_dispatched(session_id, module_id)

    def dispatch_silent(
        self,
        module_id: str,
        coro_factory: Callable[[], Awaitable[Any]],
        *,
        session_id: str | None = None,
        timeout: float | None = None,
        suppress_observation: bool = True,
        task_label: str = "silent",
    ) -> DispatchReceipt:
        """Schedule a module's background execution via SilentTaskRunner."""
        module = self._registry.get(module_id)
        if module is None or not module.enabled:
            return DispatchReceipt(
                accepted=False,
                task_id="",
                module_id=module_id,
                status="rejected_disabled",
                reason="module is not registered or disabled",
            )
        receipt = self._runner.submit(
            module_id,
            coro_factory,
            timeout=timeout,
            suppress_observation=suppress_observation,
            task_label=task_label,
        )
        if receipt.accepted and session_id:
            self._trajectory_hub.mark_silent_dispatched(session_id, module_id)
        return receipt

    # ---- Maintenance & explicit trigger ----

    async def notify_maintenance_tick(
        self,
        summary: TurnSignalSummary,
        *,
        session: Any = None,
    ) -> None:
        """Notify all enabled modules of a completed user turn for periodic maintenance."""
        maint_ctx = MaintenanceContext(
            session_id=summary.session_id,
            scope_key=summary.scope_key,
            turn_index=summary.turn_index,
            summary=summary,
            manager=self,
            session=session,
        )
        for module in self._registry.list_modules(enabled_only=True):
            try:
                await module.on_maintenance_tick(maint_ctx)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "[EvolutionManager] maintenance tick failed for module=%s: %s",
                    module.module_id,
                    exc,
                    exc_info=True,
                )

    async def trigger_explicit(
        self,
        module_id: str,
        request: ExplicitTriggerRequest,
    ) -> ExplicitTriggerResult:
        """Public explicit trigger entry replacing private rail reflection."""
        module = self._registry.get(module_id)
        if module is None:
            return ExplicitTriggerResult(
                accepted=False,
                status="rejected",
                message=f"evolution module '{module_id}' is not registered",
            )
        if not module.enabled:
            return ExplicitTriggerResult(
                accepted=False,
                status="skipped",
                message=f"evolution module '{module_id}' is disabled",
            )
        return await module.on_explicit_trigger(request)

    # ---- Shutdown ----

    async def aclose(
        self,
        *,
        timeout: float = 30.0,
        grace_timeout: float = 5.0,
        agent: Any | None = None,
    ) -> None:
        """Gracefully drain all background tasks and close every registered module."""
        cleanup_agent = agent or self._agent
        if cleanup_agent is None and self._last_agent_ref is not None:
            cleanup_agent = self._last_agent_ref()

        modules = self._registry.list_modules()
        for module in modules:
            begin_close = getattr(module, "begin_close", None)
            if callable(begin_close):
                begin_close()

        drain_error: TimeoutError | None = None
        try:
            await self._runner.aclose_all(timeout=timeout, grace_timeout=grace_timeout)
        except TimeoutError as exc:
            drain_error = exc

        if drain_error is not None:
            # Retain handles, modules, and dependencies so the host can retry
            # draining safely without racing against still-running writers.
            raise drain_error

        try:
            for module in modules:
                await self._registry.clear_module_history_attachments(module.module_id, cleanup_agent)
                try:
                    await module.aclose(timeout=timeout, grace_timeout=grace_timeout)
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "[EvolutionManager] module aclose failed for module=%s: %s",
                        module.module_id,
                        exc,
                        exc_info=True,
                    )
        finally:
            self._trajectory_hub.clear()
            self._registry.clear_all_registrations()
            self._rail = None
            self._agent = None
            self._last_agent_ref = None
            self._sys_operation = None


__all__ = ["EvolutionManager"]
