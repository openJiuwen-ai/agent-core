# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""EvolutionRegistry: hot-pluggable registry synchronizing tools, subagents, prompts, and interrupts."""

from __future__ import annotations

from collections import OrderedDict
from typing import Any

from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.tool import ToolExposure
from openjiuwen.core.runner import Runner
from openjiuwen.harness.rails.evolution.evolution_interrupt_rail import EvolutionInterruptRail
from openjiuwen.harness.rails.evolution.manager.module import EvolutionModule
from openjiuwen.harness.rails.evolution.manager.types import (
    ModuleBindingContext,
    ModuleRoutingProfile,
    ToolRegistration,
)
from openjiuwen.harness.schema.config import SubAgentConfig


def _subagent_name(config: Any) -> str:
    return str(getattr(getattr(config, "agent_card", None), "name", "") or "")


class EvolutionRegistry:
    """Manage registered EvolutionModules and keep agent runtime bindings in sync."""

    def __init__(
        self,
        *,
        interrupt_rail: EvolutionInterruptRail | None = None,
        language: str = "cn",
    ) -> None:
        self._modules: OrderedDict[str, EvolutionModule] = OrderedDict()
        self._interrupt_rail = interrupt_rail
        self._language = language
        self._bound_tools: dict[str, list[ToolRegistration]] = {}
        self._bound_subagent_names: dict[str, list[str]] = {}
        self._prompt_sections_by_module: dict[str, set[str]] = {}
        self._max_tracked_attachments_per_module: int = 512
        self._history_attachments_by_module: dict[str, OrderedDict[tuple[str, str], None]] = {}

    @property
    def language(self) -> str:
        return self._language

    @language.setter
    def language(self, value: str) -> None:
        self._language = str(value or "cn")

    @property
    def interrupt_rail(self) -> EvolutionInterruptRail | None:
        return self._interrupt_rail

    def set_interrupt_rail(self, interrupt_rail: EvolutionInterruptRail | None) -> None:
        """Bind or replace the managed EvolutionInterruptRail and sync all module specs."""
        self._interrupt_rail = interrupt_rail
        if interrupt_rail is not None:
            for module in self._modules.values():
                self.sync_module_interrupt_specs(module)

    def register(
        self,
        module: EvolutionModule,
        *,
        manager: Any,
        agent: Any | None = None,
    ) -> None:
        """Register or replace a module and immediately sync runtime bindings when attached."""
        module_id = module.module_id
        if module_id in self._modules:
            self.unregister(module_id, manager=manager, agent=agent)

        self._modules[module_id] = module
        self.sync_module_interrupt_specs(module)
        if agent is not None:
            self.bind_module_to_agent(module, manager=manager, agent=agent)
            module.on_attach(manager, agent)

    def unregister(
        self,
        module_id: str,
        *,
        manager: Any,
        agent: Any | None = None,
    ) -> EvolutionModule | None:
        """Unregister a module and remove its bound tools, subagents, prompt sections, and specs."""
        module = self._modules.pop(module_id, None)
        if module is None:
            return None

        if self._interrupt_rail is not None:
            self._interrupt_rail.unregister_owner(module_id)

        if agent is not None:
            self.unbind_module_from_agent(module_id, agent=agent)
            module.on_detach(manager, agent)
        else:
            self._bound_tools.pop(module_id, None)
            self._bound_subagent_names.pop(module_id, None)
            self._prompt_sections_by_module.pop(module_id, None)
            self._history_attachments_by_module.pop(module_id, None)
        return module

    def get(self, module_id: str) -> EvolutionModule | None:
        return self._modules.get(module_id)

    def list_modules(self, *, enabled_only: bool = False) -> list[EvolutionModule]:
        modules = list(self._modules.values())
        if enabled_only:
            return [m for m in modules if m.enabled]
        return modules

    def get_routing_profiles(self, language: str | None = None) -> list[ModuleRoutingProfile]:
        lang = language or self._language
        profiles: list[ModuleRoutingProfile] = []
        for module in self._modules.values():
            if not module.enabled:
                continue
            profile = module.get_routing_profile(lang)
            if profile is not None:
                profiles.append(profile)
        return profiles

    def get_silent_tool_names(self) -> set[str]:
        """Return all currently bound tool names marked as internal_silent."""
        names: set[str] = set()
        for regs in self._bound_tools.values():
            for reg in regs:
                if reg.internal_silent and reg.tool_name:
                    names.add(reg.tool_name)
        return names

    def record_module_prompt_section(self, module_id: str, section_name: str) -> None:
        """Track extra prompt sections injected by a module so unregister cleans them up."""
        self._prompt_sections_by_module.setdefault(module_id, set()).add(section_name)

    def get_module_prompt_sections(self, module_id: str) -> set[str]:
        """Return tracked extra prompt sections owned by a module."""
        return set(self._prompt_sections_by_module.get(module_id, set()))

    def forget_module_prompt_section(self, module_id: str, section_name: str) -> None:
        """Stop tracking a removed extra prompt section."""
        sections = self._prompt_sections_by_module.get(module_id)
        if sections is not None:
            sections.discard(section_name)
            if not sections:
                self._prompt_sections_by_module.pop(module_id, None)

    def record_module_history_attachment(self, module_id: str, session_id: str, section: str) -> None:
        """Track history attachment sections injected by a module with bounded LRU retention."""
        bucket = self._history_attachments_by_module.setdefault(module_id, OrderedDict())
        key = (session_id, section)
        bucket[key] = None
        bucket.move_to_end(key)
        while len(bucket) > self._max_tracked_attachments_per_module:
            bucket.popitem(last=False)

    def get_module_history_attachments(self, module_id: str, session_id: str | None = None) -> set[tuple[str, str]]:
        """Return tracked ``(session_id, section)`` pairs for a module."""
        entries = self._history_attachments_by_module.get(module_id)
        if not entries:
            return set()
        if session_id is None:
            return set(entries.keys())
        return {(sid, sec) for sid, sec in entries.keys() if sid == session_id}

    def forget_module_history_attachment(self, module_id: str, session_id: str, section: str) -> None:
        """Stop tracking a cleared history attachment section."""
        entries = self._history_attachments_by_module.get(module_id)
        if entries is not None:
            entries.pop((session_id, section), None)
            if not entries:
                self._history_attachments_by_module.pop(module_id, None)

    async def clear_module_history_attachments(
        self,
        module_id: str,
        agent: Any | None,
        *,
        session_id: str | None = None,
    ) -> None:
        """Clear tracked history attachments owned by ``module_id`` from prompt_attachment_manager."""
        tracked = self.get_module_history_attachments(module_id, session_id=session_id)
        if not tracked:
            return
        attachment_manager = getattr(agent, "prompt_attachment_manager", None) if agent is not None else None
        if attachment_manager is not None:
            clear_fn = getattr(attachment_manager, "clear_section", None)
            if callable(clear_fn):
                for sid, section in tracked:
                    try:
                        await clear_fn(session_id=sid, section=section)
                    except Exception as exc:  # noqa: BLE001
                        logger.debug(
                            "[EvolutionRegistry] failed to clear attachment module=%s session=%s section=%s: %s",
                            module_id,
                            sid,
                            section,
                            exc,
                        )
        for sid, section in tracked:
            self.forget_module_history_attachment(module_id, sid, section)

    def evict_session(self, session_id: str) -> None:
        """Drop tracked history attachment records for an evicted session across all modules."""
        if not session_id:
            return
        for module_id in list(self._history_attachments_by_module.keys()):
            entries = self._history_attachments_by_module.get(module_id)
            if not entries:
                continue
            for key in [k for k in entries.keys() if k[0] == session_id]:
                entries.pop(key, None)
            if not entries:
                self._history_attachments_by_module.pop(module_id, None)

    def clear_all_registrations(self) -> None:
        """Drop all module references and tracking tables during manager shutdown."""
        self._modules.clear()
        self._bound_tools.clear()
        self._bound_subagent_names.clear()
        self._prompt_sections_by_module.clear()
        self._history_attachments_by_module.clear()
        self._interrupt_rail = None

    def bind_all_to_agent(self, *, manager: Any, agent: Any) -> None:
        """Bind all registered modules' tools, subagents, and specs onto an agent."""
        for module in self._modules.values():
            self.sync_module_interrupt_specs(module)
            self.bind_module_to_agent(module, manager=manager, agent=agent)
            module.on_attach(manager, agent)

    def unbind_all_from_agent(self, *, manager: Any, agent: Any) -> None:
        """Remove all module bindings from an agent without discarding registered modules."""
        for module_id, module in list(self._modules.items()):
            self.unbind_module_from_agent(module_id, agent=agent)
            module.on_detach(manager, agent)

    def sync_after_reload(self, *, manager: Any, agent: Any) -> None:
        """Re-apply subagent configs and tool bindings after DeepAgent hot reload."""
        for module in self._modules.values():
            self.sync_module_interrupt_specs(module)
            self.bind_module_to_agent(module, manager=manager, agent=agent)

    def bind_module_to_agent(
        self,
        module: EvolutionModule,
        *,
        manager: Any,
        agent: Any,
    ) -> None:
        """Idempotently bind one module's tools and subagents onto an agent."""
        module_id = module.module_id
        previous_tools = self._bound_tools.pop(module_id, [])
        if previous_tools:
            self._unregister_runtime_tools(agent, previous_tools)

        agent_id = getattr(getattr(agent, "card", None), "id", None)
        context = ModuleBindingContext(
            agent=agent,
            manager=manager,
            language=self._language,
            agent_id=str(agent_id) if agent_id else None,
        )

        registrations = list(module.get_tools(context))
        if registrations:
            self._register_runtime_tools(agent, registrations)
            self._bound_tools[module_id] = registrations

        previous_subagents = self._bound_subagent_names.pop(module_id, [])
        if previous_subagents:
            self._remove_subagents(agent, set(previous_subagents))

        subagents = list(module.get_subagents(context))
        if subagents:
            self._merge_subagents(agent, subagents)
            self._bound_subagent_names[module_id] = [
                name for name in (_subagent_name(cfg) for cfg in subagents) if name
            ]

    def unbind_module_from_agent(self, module_id: str, *, agent: Any) -> None:
        """Remove one module's tools, subagents, and extra prompt sections from an agent."""
        tools = self._bound_tools.pop(module_id, [])
        if tools:
            self._unregister_runtime_tools(agent, tools)

        subagent_names = self._bound_subagent_names.pop(module_id, [])
        if subagent_names:
            self._remove_subagents(agent, set(subagent_names))

        extra_sections = self._prompt_sections_by_module.pop(module_id, set())
        prompt_builder = getattr(agent, "system_prompt_builder", None)
        if prompt_builder is not None:
            for section_name in extra_sections:
                prompt_builder.remove_section(section_name)

    def sync_module_interrupt_specs(self, module: EvolutionModule) -> None:
        """Refresh the registered interrupt specs owned by a single evolution module."""
        if self._interrupt_rail is None:
            return
        self._interrupt_rail.unregister_owner(module.module_id)
        specs = list(module.get_interrupt_specs())
        if specs:
            self._interrupt_rail.register_specs(specs)

    @classmethod
    def _register_runtime_tools(cls, agent: Any, registrations: list[ToolRegistration]) -> None:
        tools = [reg.tool for reg in registrations]
        ability_manager = getattr(agent, "ability_manager", None)
        if ability_manager is not None and hasattr(ability_manager, "add_ability"):
            for reg in registrations:
                cls._apply_direct_exposure(reg)
                ability_manager.add_ability(reg.tool.card, reg.tool)
            return
        Runner.resource_mgr.add_tool(tools)
        if ability_manager is not None:
            for reg in registrations:
                cls._apply_direct_exposure(reg)
                ability_manager.add(reg.tool.card)

    @staticmethod
    def _apply_direct_exposure(reg: ToolRegistration) -> None:
        if not reg.direct_exposure:
            return
        card = getattr(reg.tool, "card", None)
        if card is None:
            return
        try:
            card.exposure = ToolExposure.DIRECT
            set_declared = getattr(card, "set_exposure_declared", None)
            if callable(set_declared):
                set_declared(True)
        except Exception as exc:  # noqa: BLE001
            logger.debug(
                "[EvolutionRegistry] failed to set DIRECT exposure for tool=%s: %s",
                reg.tool_name,
                exc,
            )

    @staticmethod
    def _unregister_runtime_tools(agent: Any, registrations: list[ToolRegistration]) -> None:
        ability_manager = getattr(agent, "ability_manager", None)
        getter = getattr(ability_manager, "get", None) if ability_manager is not None else None
        if ability_manager is not None and hasattr(ability_manager, "remove_ability"):
            for reg in registrations:
                name = reg.tool_name
                if not name:
                    continue
                card = getattr(reg.tool, "card", None)
                if callable(getter) and card is not None:
                    current = getter(name)
                    if current is not None and current is not card:
                        continue
                ability_manager.remove_ability(name)
            return
        for reg in registrations:
            name = reg.tool_name
            card = getattr(reg.tool, "card", None)
            if name and ability_manager is not None:
                should_remove = True
                if callable(getter) and card is not None:
                    current = getter(name)
                    if current is not None and current is not card:
                        should_remove = False
                if should_remove:
                    ability_manager.remove(name)
            tool_id = getattr(card, "id", None)
            if tool_id:
                Runner.resource_mgr.remove_tool(tool_id)

    @staticmethod
    def _merge_subagents(agent: Any, configs: list[SubAgentConfig]) -> None:
        deep_config = getattr(agent, "deep_config", None)
        if deep_config is None:
            return
        incoming_names = {_subagent_name(cfg) for cfg in configs if _subagent_name(cfg)}
        existing = list(getattr(deep_config, "subagents", None) or [])
        filtered = [item for item in existing if _subagent_name(item) not in incoming_names]
        deep_config.subagents = [*filtered, *configs]

    @staticmethod
    def _remove_subagents(agent: Any, names: set[str]) -> None:
        deep_config = getattr(agent, "deep_config", None)
        if deep_config is None:
            return
        existing = list(getattr(deep_config, "subagents", None) or [])
        deep_config.subagents = [item for item in existing if _subagent_name(item) not in names]


__all__ = ["EvolutionRegistry"]
