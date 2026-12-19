# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Cancellation during ``apply_extension_hot`` must roll back already-bound parts.

Regression for the "Tool already bound: <name>" failure seen when a caller
cancels a plugin load while a later part is still awaiting: the parts bound
before the suspend point stayed on the agent, and the next load of the same
package then failed the hard-coded duplicate check in ``_bind_tool``.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, Optional

import pytest

from openjiuwen.core.foundation.tool import ToolCard
from openjiuwen.harness import extension_binder
from openjiuwen.harness.resources.extension_resolver import ExtensionParts, ResourceKind, ResourceRef


class _FakeAbilityManager:
    def __init__(self) -> None:
        self.tools: dict[str, ToolCard] = {}

    def get(self, name: str) -> Optional[ToolCard]:
        return self.tools.get(name)

    def add(self, card: ToolCard, *args: Any, **kwargs: Any) -> None:
        self.tools[card.name] = card

    def add_ability(self, card: ToolCard, resource: Any) -> None:
        self.tools[card.name] = card

    def remove_ability(self, name: str) -> Optional[ToolCard]:
        return self.tools.pop(name, None)


class _FakeAgent:
    def __init__(self) -> None:
        self.ability_manager = _FakeAbilityManager()
        self.card = SimpleNamespace(id="owner-1")
        self.deep_config = SimpleNamespace(tools=None, mcps=None, skills=None)

    async def register_rail(self, rail: Any) -> None:
        return None

    async def unregister_rail(self, rail: Any) -> None:
        return None

    def find_rail_by_name(self, name: str) -> None:
        return None

    def find_rails_by_type(self, types: Any) -> list:
        return []


def _card(name: str) -> ToolCard:
    return ToolCard(id=name, name=name, description=f"{name} tool")


@pytest.mark.asyncio
async def test_cancel_during_skill_phase_unbinds_bound_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    reached_skill_phase = asyncio.Event()

    async def _hanging_bind_skill(agent: Any, skill: Any) -> ResourceRef:
        reached_skill_phase.set()
        await asyncio.sleep(30)
        return ResourceRef(kind=ResourceKind.SKILL, identity="unreachable")

    monkeypatch.setattr(extension_binder, "_bind_skill", _hanging_bind_skill)

    agent = _FakeAgent()
    parts = ExtensionParts(tools=[_card("document_exporter")], skills=[object()])
    task = asyncio.create_task(extension_binder.apply_extension_hot(agent, parts))
    await reached_skill_phase.wait()
    assert agent.ability_manager.get("document_exporter") is not None

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert agent.ability_manager.get("document_exporter") is None
    assert agent.deep_config.tools is None


@pytest.mark.asyncio
async def test_cancel_during_skill_binding_restores_skill_rail(monkeypatch: pytest.MonkeyPatch) -> None:
    """``_bind_skill`` restores ``skills_dir`` when ``reload_skills`` is cancelled."""

    class _HangingSkillRail:
        def __init__(self) -> None:
            self.skills_dir = ["/host/skills"]
            self.enabled_skills = {"host_skill"}
            self.enable_cache = True
            self.cleared = False

        def clear_skills(self) -> None:
            self.cleared = True

        async def reload_skills(self) -> None:
            await asyncio.sleep(30)

    rail = _HangingSkillRail()
    agent = _FakeAgent()
    monkeypatch.setattr(type(agent), "find_rails_by_type", lambda self, types: [rail], raising=False)

    skill = SimpleNamespace(directory="/pkg/skills/content-drafting", mode="all")
    monkeypatch.setattr(extension_binder, "_is_skill_leaf_dir", lambda path: False)

    task = asyncio.create_task(extension_binder._bind_skill(agent, skill))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert rail.skills_dir == ["/host/skills"]
    assert rail.enabled_skills == {"host_skill"}
    assert agent.deep_config.skills is None
