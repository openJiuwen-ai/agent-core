# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tests that registration keeps ``ToolCard.exposure`` runtime metadata."""

from __future__ import annotations

import pytest

from openjiuwen.core.foundation.tool import ToolCard, ToolExposure
from openjiuwen.core.single_agent.ability_manager import AbilityManager
from openjiuwen.core.single_agent.schema.agent_card import AgentCard


def test_ability_manager_registration_preserves_card_exposure():
    manager = AbilityManager(owner_id="exposure-test-agent")
    card = ToolCard(
        id="deferred-tool",
        name="deferred_tool",
        exposure=ToolExposure.DEFERRED,
    )

    result = manager.add(card)

    assert result.added is True
    registered = manager.get("deferred_tool")
    assert registered is card
    assert registered.exposure is ToolExposure.DEFERRED


def test_progressive_registration_defaults_to_deferred_but_tool_search_is_direct():
    manager = AbilityManager(owner_id="progressive-agent")
    manager.set_tool_exposure_policy(True, direct_tool_names={"tool_search"})

    ordinary = ToolCard(id="ordinary", name="ordinary")
    search = ToolCard(id="search", name="tool_search")
    explicit_direct = ToolCard(
        id="direct",
        name="direct",
        exposure=ToolExposure.DIRECT,
    )

    assert manager.add(ordinary).added is True
    assert manager.add(search).added is True
    assert manager.add(explicit_direct).added is True

    assert manager.get("ordinary").exposure is ToolExposure.DEFERRED
    assert manager.get("tool_search").exposure is ToolExposure.DIRECT
    assert manager.get("direct").exposure is ToolExposure.DIRECT


def test_non_progressive_registration_defaults_to_direct():
    manager = AbilityManager(owner_id="normal-agent")
    manager.set_tool_exposure_policy(False, direct_tool_names={"tool_search"})
    card = ToolCard(id="ordinary", name="ordinary")

    assert manager.add(card).added is True
    assert manager.get("ordinary").exposure is ToolExposure.DIRECT


def test_dynamic_registration_changes_registry_revision():
    manager = AbilityManager(owner_id="revision-agent")
    manager.set_tool_exposure_policy(True)

    assert manager.add(ToolCard(id="deferred", name="deferred")).added is True
    registry_revision = manager.registry_revision
    assert manager.add(
        ToolCard(id="direct", name="direct", exposure=ToolExposure.DIRECT)
    ).added is True
    assert manager.registry_revision == registry_revision + 1


def test_shared_card_exposure_is_fixed_on_first_registration():
    card = ToolCard(id="shared", name="shared")
    progressive = AbilityManager(owner_id="progressive")
    progressive.set_tool_exposure_policy(True)

    assert progressive.add(card).added is True
    assert card.exposure is ToolExposure.DEFERRED

    # Exposure belongs to the ToolCard. Reusing the same card instance in a
    # second manager keeps that registration-time decision; callers that need a
    # different policy should provide a separate card or an explicit value.
    normal = AbilityManager(owner_id="normal")
    normal.set_tool_exposure_policy(False)
    assert normal.add(card).added is True
    assert card.exposure is ToolExposure.DEFERRED


def test_stateless_shared_card_not_frozen_by_earlier_progressive_false_agent():
    """A stateless (process-shared) card must not be pinned to DIRECT by an
    earlier agent built with progressive=False; each manager resolves under its
    own policy and ``list()`` restores that resolution onto the shared card."""
    card = ToolCard(id="read_docx", name="read_docx")
    card.stateless = True

    early = AbilityManager(owner_id="early")
    early.set_tool_exposure_policy(False)
    assert early.add(card).added is True
    assert early.get("read_docx").exposure is ToolExposure.DIRECT

    leader = AbilityManager(owner_id="leader")
    leader.set_tool_exposure_policy(True)
    assert leader.add(card).added is True
    # The progressive=True manager resolves DEFERRED despite the earlier
    # progressive=False registration of the same shared singleton.
    assert leader.get("read_docx").exposure is ToolExposure.DEFERRED

    # Each manager's list() restores its own resolution onto the shared card.
    early_exposures = {c.name: c.exposure for c in early.list()}
    leader_exposures = {c.name: c.exposure for c in leader.list()}
    assert early_exposures["read_docx"] is ToolExposure.DIRECT
    assert leader_exposures["read_docx"] is ToolExposure.DEFERRED


def test_stateless_shared_card_get_restores_per_manager_exposure():
    """The progressive gate reads ``card.exposure`` through ``get()``
    (progressive_tool_rail.before_tool_call), not ``list()``. Each manager's
    ``get()`` must restore its own resolution onto the shared stateless card so
    a polluting write by another agent's read/registration does not leak across
    managers."""
    card = ToolCard(id="read_docx", name="read_docx")
    card.stateless = True

    early = AbilityManager(owner_id="early")
    early.set_tool_exposure_policy(False)
    assert early.add(card).added is True

    leader = AbilityManager(owner_id="leader")
    leader.set_tool_exposure_policy(True)
    assert leader.add(card).added is True

    # ``early.list()`` mutates the shared card back to DIRECT (early's value).
    # ``leader.get()`` must restore DEFERRED so the progressive gate reads the
    # leader's own policy, not early's.
    assert {c.name: c.exposure for c in early.list()}["read_docx"] is ToolExposure.DIRECT
    assert leader.get("read_docx").exposure is ToolExposure.DEFERRED
    assert early.get("read_docx").exposure is ToolExposure.DIRECT

    # Interleaved access: each ``get()`` restores the caller's own resolution,
    # regardless of which manager last wrote the shared field.
    leader.get("read_docx")
    early.get("read_docx")
    assert leader.get("read_docx").exposure is ToolExposure.DEFERRED
    assert early.get("read_docx").exposure is ToolExposure.DIRECT


def test_stateless_shared_card_hot_reconfigure_re_resolves_exposure():
    """Switching progressive policy re-resolves stateless cards instead of
    leaving them pinned to the previous decision."""
    card = ToolCard(id="read_docx", name="read_docx")
    card.stateless = True

    manager = AbilityManager(owner_id="leader")
    manager.set_tool_exposure_policy(True)
    assert manager.add(card).added is True
    assert card.exposure is ToolExposure.DEFERRED

    # Hot-reconfigure to progressive=False re-resolves to DIRECT.
    manager.set_tool_exposure_policy(False)
    assert card.exposure is ToolExposure.DIRECT
    assert {c.name: c.exposure for c in manager.list()}["read_docx"] is ToolExposure.DIRECT

    # Switching back to progressive=True re-resolves to DEFERRED.
    manager.set_tool_exposure_policy(True)
    assert {c.name: c.exposure for c in manager.list()}["read_docx"] is ToolExposure.DEFERRED


def test_stateless_shared_card_remove_clears_per_manager_exposure():
    """Removing a stateless card clears the per-manager exposure tracking."""
    card = ToolCard(id="read_docx", name="read_docx")
    card.stateless = True

    manager = AbilityManager(owner_id="leader")
    manager.set_tool_exposure_policy(True)
    assert manager.add(card).added is True
    assert "read_docx" in manager._stateless_tool_exposures

    assert manager.remove("read_docx") is card
    assert "read_docx" not in manager._stateless_tool_exposures


def test_tool_card_exposure_marker_uses_public_accessors():
    card = ToolCard(id="marker", name="marker")

    assert card.get_exposure_declared() is None
    card.set_exposure_declared(True)
    assert card.get_exposure_declared() is True


@pytest.mark.asyncio
async def test_hidden_agent_card_remains_registered_but_is_not_model_visible():
    manager = AbilityManager(owner_id="hidden-agent-test")
    card = AgentCard(id="subagent", name="subagent", description="delegate")

    result = manager.add(card, expose_agent_cards=False)

    assert result.added is True
    assert manager.get("subagent") is card
    assert card in manager.list()
    assert all(tool.name != "subagent" for tool in await manager.list_tool_info())

    visible_card = AgentCard(
        id="visible-agent",
        name="visible-agent",
        description="callable",
    )
    assert manager.add(visible_card).added is True
    assert any(tool.name == "visible-agent" for tool in await manager.list_tool_info())

    assert manager.remove("subagent") is card
    assert manager.get("subagent") is None


def test_ability_manager_revision_changes_only_when_registry_changes():
    manager = AbilityManager(owner_id="revision-test-agent")
    first = ToolCard(id="first", name="first")
    duplicate_id = ToolCard(id="different", name="first")

    assert manager.registry_revision == 0
    assert manager.add(first).added is True
    assert manager.registry_revision == 1

    # A conflicting name is rejected and must not invalidate a cached index.
    assert manager.add(duplicate_id).added is False
    assert manager.registry_revision == 1

    assert manager.remove("first") is first
    assert manager.registry_revision == 2
    assert manager.remove("first") is None
    assert manager.registry_revision == 2
