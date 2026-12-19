# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from openjiuwen.harness.prompts.sections.memory import build_memory_section
from openjiuwen.harness.prompts.prompt_attachment_manager import PromptAttachmentManager
from openjiuwen.harness.rails.memory.memory_rail import MemoryRail


class _PromptBuilder:
    def __init__(self) -> None:
        self.language = "en"
        self.added_sections = []
        self.removed_sections = []

    def add_section(self, section) -> None:
        self.added_sections.append(section)

    def remove_section(self, section_name) -> None:
        self.removed_sections.append(section_name)


def _make_ctx() -> SimpleNamespace:
    return SimpleNamespace(
        session=SimpleNamespace(session_id="sess1"),
        inputs=None,
        extra={},
    )


def _make_rail(*, read_only: bool) -> MemoryRail:
    rail = MemoryRail(embedding_config=Mock())
    rail.system_prompt_builder = _PromptBuilder()
    rail._is_read_only = read_only
    return rail


@pytest.mark.asyncio
async def test_native_memory_uses_daily_attachment() -> None:
    rail = MemoryRail(embedding_config=Mock())
    agent = SimpleNamespace(
        system_prompt_builder=_PromptBuilder(), prompt_attachment_manager=PromptAttachmentManager(),
        load_state=lambda session: SimpleNamespace(plan_mode=SimpleNamespace(mode="normal")),
    )
    rail._register_memory_tools = Mock()
    rail.init(agent)
    rail._load_recent_daily_memory = AsyncMock(return_value="A recorded fact")
    ctx = _make_ctx()
    ctx.agent = agent
    ctx.session.get_session_id = lambda: "sess1"
    await rail.before_model_call(ctx)
    assert [item.name for item in agent.system_prompt_builder.added_sections] == ["memory_read_write"]
    (attachment,) = await agent.prompt_attachment_manager.collect_for_session("sess1")
    assert attachment.section == "daily_memory_context"
    assert attachment.content == "A recorded fact"

    rail._load_recent_daily_memory.return_value = None
    await rail.before_model_call(ctx)
    assert not await agent.prompt_attachment_manager.collect_for_session("sess1")


@pytest.mark.asyncio
async def test_memory_policy_uses_system_section_for_normal_invokes() -> None:
    rail = _make_rail(read_only=False)

    await rail.before_model_call(_make_ctx())

    assert rail.system_prompt_builder.removed_sections == ["memory", "daily_memory_context"]
    assert [section.name for section in rail.system_prompt_builder.added_sections] == ["memory_read_write"]


@pytest.mark.asyncio
async def test_memory_policy_uses_system_section_for_read_only_invokes() -> None:
    rail = _make_rail(read_only=True)

    await rail.before_model_call(_make_ctx())

    assert rail.system_prompt_builder.removed_sections == ["memory", "daily_memory_context"]
    assert [section.name for section in rail.system_prompt_builder.added_sections] == ["memory_read_write"]


def test_memory_policy_adds_read_only_rule_for_read_only_runs() -> None:
    normal = build_memory_section(language="en", read_only=False, is_proactive=True).render("en")
    read_only = build_memory_section(language="en", read_only=True, is_proactive=True).render("en")
    passive = build_memory_section(language="en", read_only=False, is_proactive=False).render("en")

    assert normal in read_only
    assert "This run is read-only" in read_only
    assert "This run is read-only" not in normal
    assert "{today_date}" not in normal
    assert "YYYY-MM-DD.md" in normal
    assert "YYYY-MM-DD.md" not in passive
