# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from openjiuwen.core.context_engine.context.context import SessionModelContext
from openjiuwen.core.context_engine.schema.config import ContextEngineConfig
from openjiuwen.core.foundation.llm.schema.message import SystemMessage
from openjiuwen.core.foundation.tool import ToolCard, ToolExposure, ToolInfo
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, ModelCallInputs, ToolCallInputs
from openjiuwen.harness.prompts.builder import PromptSection, SystemPromptBuilder
from openjiuwen.harness.prompts.prompt_attachment_manager import (
    PROMPT_ATTACHMENT_REBUILD_CALLBACKS_KEY,
    PromptAttachmentManager,
)
from openjiuwen.harness.rails.progressive_tool_rail import ProgressiveToolRail
from openjiuwen.harness.schema.config import DeepAgentConfig


class _FakeSession:
    def __init__(self, state=None):
        self._state = dict(state or {})

    def get_state(self, key):
        return self._state.get(key)

    def update_state(self, updates):
        self._state.update(updates)


class _AttachmentSession(_FakeSession):
    def __init__(self, session_id="session-1", state=None):
        super().__init__(state=state)
        self.session_id = session_id

    def get_session_id(self):
        return self.session_id


class _ToolRegistry:
    def __init__(self, cards):
        self.cards = list(cards)

    def list(self):
        return list(self.cards)


def _deferred_card(name, description):
    return ToolCard(
        id=name,
        name=name,
        description=description,
        input_params={"type": "object", "properties": {}},
        exposure=ToolExposure.DEFERRED,
    )


class _TestableProgressiveToolRail(ProgressiveToolRail):
    """Test-only helper for seeding cached tool state."""

    def seed_cached_tools(self, *, meta_tool_names, all_tool_infos) -> None:
        self._meta_tool_names = set(meta_tool_names)
        self._cached_all_tool_infos = list(all_tool_infos)


@pytest.mark.asyncio
async def test_before_model_call_updates_builder_and_keeps_preview_messages_intact():
    config = DeepAgentConfig(
        progressive_tool_enabled=True,
        language="cn",
    )
    rail = _TestableProgressiveToolRail(config)
    rail.seed_cached_tools(
        meta_tool_names={"tool_search", "tool_call"},
        all_tool_infos=[
            ToolInfo(name="tool_search", description="Search the tool registry"),
            ToolInfo(name="tool_call", description="Execute a search result"),
            ToolInfo(name="loaded_tool", description="Previously discovered tool"),
            ToolInfo(name="hidden_tool", description="Hidden tool"),
        ],
    )

    builder = SystemPromptBuilder(language="cn")
    builder.add_section(PromptSection(
        name="identity",
        content={"cn": "Base system prompt.", "en": "Base system prompt."},
    ))
    agent = Mock(system_prompt_builder=builder)

    preview_messages = [SystemMessage(content="preview prompt")]
    ctx = AgentCallbackContext(
        agent=agent,
        inputs=ModelCallInputs(
            messages=preview_messages,
            tools=[
                ToolInfo(name="tool_search", description="Search the tool registry"),
                ToolInfo(name="tool_call", description="Execute a search result"),
                ToolInfo(name="loaded_tool", description="Already loaded tool"),
                ToolInfo(name="hidden_tool", description="Hidden tool"),
            ],
        ),
        session=_FakeSession(),
    )

    await rail.before_model_call(ctx)

    prompt = builder.build()
    assert "Base system prompt." in prompt
    assert "## 工具导航" not in prompt
    assert "# 工具选路与发现" in prompt
    assert "用 tool_call 执行延迟工具" in prompt
    assert preview_messages[0].content == "preview prompt"
    assert [tool.name for tool in ctx.inputs.tools] == ["tool_search", "tool_call"]


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_registry", [False, True])
async def test_compact_root_progressive_tool_directory_uses_first_attachment(invalid_registry):
    rail = ProgressiveToolRail(DeepAgentConfig(progressive_tool_enabled=True, language="en"))
    builder = SystemPromptBuilder(language="en")
    manager = PromptAttachmentManager(language="en")
    agent = SimpleNamespace(
        system_prompt_builder=builder,
        ability_manager=_ToolRegistry([_deferred_card("calendar_query", "Read events")]),
        prompt_attachment_manager=manager,
        load_state=lambda session: SimpleNamespace(plan_mode=SimpleNamespace(mode="normal")),
    )
    rail.enable_catalog_attachment()
    session = _AttachmentSession()
    ctx = AgentCallbackContext(
        agent=agent, session=session,
        inputs=ModelCallInputs(tools=[ToolInfo(name="tool_search", description="Search tools")]),
    )
    if invalid_registry:
        ctx.extra[PROMPT_ATTACHMENT_REBUILD_CALLBACKS_KEY] = []
    await rail.before_model_call(ctx)

    (item,) = await manager.collect_for_session(session.session_id)
    assert item.section == "progressive_deferred_tools"
    assert item.metadata["catalog_mode"] == "snapshot"
    assert "calendar_query" in item.content
    assert builder.has_section("tool_selection_and_discovery")
    assert "calendar_query" not in builder.build()

    agent.ability_manager.cards.append(_deferred_card("calendar_update", "Update events"))
    await ctx.extra[PROMPT_ATTACHMENT_REBUILD_CALLBACKS_KEY][item.section]()
    (rebuilt,) = await manager.collect_for_session(session.session_id)
    assert rebuilt.metadata["catalog_mode"] == "snapshot"
    assert "calendar_query" in rebuilt.content and "calendar_update" in rebuilt.content


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("language", "version_label"),
    [("cn", "目录版本："), ("en", "Catalog version: ")],
)
async def test_first_published_catalog_is_version_one_when_tools_register_after_before_invoke(language, version_label):
    rail = ProgressiveToolRail(DeepAgentConfig(progressive_tool_enabled=True, language=language))
    manager = PromptAttachmentManager(language=language)
    agent = SimpleNamespace(
        system_prompt_builder=SystemPromptBuilder(language=language),
        ability_manager=_ToolRegistry([_deferred_card("calendar_query", "Read events")]),
        prompt_attachment_manager=manager,
    )
    rail.enable_catalog_attachment()
    session = _AttachmentSession()
    ctx = AgentCallbackContext(agent=agent, session=session, inputs=ModelCallInputs(tools=[]))

    # turn.start handlers run between before_invoke and the first model call.
    await rail.before_invoke(ctx)
    agent.ability_manager.cards.append(_deferred_card("memory_search", "Search memory"))
    await rail.before_model_call(ctx)

    (first,) = await manager.collect_for_session(session.session_id)
    assert first.metadata["catalog_mode"] == "snapshot"
    assert first.metadata["catalog_version"] == 1
    assert f"{version_label}1\n" in first.content
    assert "calendar_query" in first.content and "memory_search" in first.content

    # An unchanged turn keeps the version; a change after publication advances it.
    await rail.before_invoke(ctx)
    await rail.before_model_call(ctx)
    (unchanged,) = await manager.collect_for_session(session.session_id)
    assert unchanged.metadata["catalog_version"] == 1

    agent.ability_manager.cards.append(_deferred_card("calendar_update", "Update events"))
    await rail.before_model_call(ctx)
    (updated,) = await manager.collect_for_session(session.session_id)
    assert updated.metadata["catalog_version"] == 2
    assert "calendar_update" in updated.content


@pytest.mark.asyncio
async def test_deferred_catalog_uses_initial_snapshot_then_incremental_attachments():
    config = DeepAgentConfig(progressive_tool_enabled=True, language="cn")
    rail = ProgressiveToolRail(config)
    registry = _ToolRegistry(
        [
            _deferred_card("cron_create", "创建定时任务"),
            _deferred_card("calendar_query", "查询日历事件"),
        ]
    )
    attachment_manager = PromptAttachmentManager(language="cn")
    builder = SystemPromptBuilder(language="cn")
    builder.add_section(
        PromptSection(
            name="identity",
            content={"cn": "Base system prompt.", "en": "Base system prompt."},
        )
    )
    agent = SimpleNamespace(
        system_prompt_builder=builder,
        ability_manager=registry,
        prompt_attachment_manager=attachment_manager,
    )
    session = _AttachmentSession()
    context = SessionModelContext(
        "ctx-1",
        session.session_id,
        ContextEngineConfig(),
        history_messages=[],
        processors=[],
    )
    ctx = AgentCallbackContext(
        agent=agent,
        inputs=ModelCallInputs(tools=[]),
        session=session,
        context=context,
    )

    await rail.before_model_call(ctx)
    await attachment_manager.add_section(
        session_id=session.session_id,
        section="runtime",
        kind="runtime",
        source="test.runtime",
        content="runtime state",
    )
    assert await attachment_manager.sync_to_context(context, session.session_id) is not None
    initial_prompt = builder.build()
    assert "cron_create" in initial_prompt
    assert "calendar_query" in initial_prompt
    assert "session 初始目录" in initial_prompt

    await rail.before_model_call(ctx)
    assert await attachment_manager.sync_to_context(context, session.session_id) is None

    registry.cards.append(_deferred_card("mail_search", "搜索邮件"))
    await rail.before_model_call(ctx)
    delta = await attachment_manager.sync_to_context(context, session.session_id)

    assert delta is not None
    assert "mail_search" in delta.content
    assert "cron_create" not in delta.content
    assert "calendar_query" not in delta.content
    assert "mail_search" not in builder.build()
    assert len(context.get_messages()) == 2


@pytest.mark.asyncio
async def test_deferred_catalog_delta_reports_updates_and_removals():
    config = DeepAgentConfig(progressive_tool_enabled=True, language="cn")
    rail = ProgressiveToolRail(config)
    original = _deferred_card("cron_create", "创建定时任务")
    removed = _deferred_card("calendar_query", "查询日历事件")
    registry = _ToolRegistry([original, removed])
    manager = PromptAttachmentManager(language="cn")
    builder = SystemPromptBuilder(language="cn")
    agent = SimpleNamespace(
        system_prompt_builder=builder,
        ability_manager=registry,
        prompt_attachment_manager=manager,
    )
    session = _AttachmentSession()
    context = SessionModelContext(
        "ctx-2",
        session.session_id,
        ContextEngineConfig(),
        history_messages=[],
        processors=[],
    )
    ctx = AgentCallbackContext(
        agent=agent,
        inputs=ModelCallInputs(tools=[]),
        session=session,
        context=context,
    )

    await rail.before_model_call(ctx)
    await manager.add_section(
        session_id=session.session_id,
        section="runtime",
        kind="runtime",
        source="test.runtime",
        content="runtime state",
    )
    await manager.sync_to_context(context, session.session_id)

    original.description = "创建和更新定时任务"
    registry.cards = [original]
    await rail.before_model_call(ctx)
    delta = await manager.sync_to_context(context, session.session_id)

    assert delta is not None
    assert "创建和更新定时任务" in delta.content
    assert "calendar_query" in delta.content
    assert "修改" in delta.content
    assert "删除" in delta.content
    assert "当前不可用" in delta.content


@pytest.mark.asyncio
async def test_deferred_catalog_delta_reports_parameter_schema_changes():
    config = DeepAgentConfig(progressive_tool_enabled=True, language="cn")
    rail = ProgressiveToolRail(config)
    original = _deferred_card("cron_create", "创建定时任务")
    registry = _ToolRegistry([original])
    manager = PromptAttachmentManager(language="cn")
    builder = SystemPromptBuilder(language="cn")
    agent = SimpleNamespace(
        system_prompt_builder=builder,
        ability_manager=registry,
        prompt_attachment_manager=manager,
    )
    session = _AttachmentSession()
    context = SessionModelContext(
        "ctx-schema-change",
        session.session_id,
        ContextEngineConfig(),
        history_messages=[],
        processors=[],
    )
    ctx = AgentCallbackContext(
        agent=agent,
        inputs=ModelCallInputs(tools=[]),
        session=session,
        context=context,
    )

    await rail.before_model_call(ctx)
    await manager.add_section(
        session_id=session.session_id,
        section="runtime",
        kind="runtime",
        source="test.runtime",
        content="runtime state",
    )
    await manager.sync_to_context(context, session.session_id)

    original.input_params["properties"]["starts_at"] = {"type": "string"}
    await rail.before_model_call(ctx)
    delta = await manager.sync_to_context(context, session.session_id)

    assert delta is not None
    assert "cron_create" in delta.content
    assert "修改" in delta.content


@pytest.mark.asyncio
async def test_deferred_catalog_does_not_repeat_after_session_state_reset():
    """The materialized attachment remains the diff baseline after a reload."""

    config = DeepAgentConfig(progressive_tool_enabled=True, language="cn")
    registry = _ToolRegistry([_deferred_card("cron_create", "创建定时任务")])
    manager = PromptAttachmentManager(language="cn")
    builder = SystemPromptBuilder(language="cn")
    agent = SimpleNamespace(
        system_prompt_builder=builder,
        ability_manager=registry,
        prompt_attachment_manager=manager,
    )
    session = _AttachmentSession()
    context = SessionModelContext(
        "ctx-state-reset",
        session.session_id,
        ContextEngineConfig(),
        history_messages=[],
        processors=[],
    )

    ctx = AgentCallbackContext(
        agent=agent,
        inputs=ModelCallInputs(tools=[]),
        session=session,
        context=context,
    )

    # Establish the initial static directory and an attachment-history
    # snapshot so later changes are emitted as deltas.
    rail = ProgressiveToolRail(config)
    await rail.before_model_call(ctx)
    await manager.add_section(
        session_id=session.session_id,
        section="runtime",
        kind="runtime",
        source="test.runtime",
        content="runtime state",
    )
    await manager.sync_to_context(context, session.session_id)

    registry.cards.append(_deferred_card("mail_search", "搜索邮件"))
    await rail.before_model_call(ctx)
    added = await manager.sync_to_context(context, session.session_id)
    assert added is not None
    assert "mail_search" in added.content

    # A hot reload can replace the rail/session state while retaining the
    # attachment manager.  The same catalog must not produce a new message.
    session._state.clear()
    reloaded_rail = ProgressiveToolRail(config)
    await reloaded_rail.before_model_call(ctx)
    assert await manager.sync_to_context(context, session.session_id) is None

    # The same guarantee applies to a repeated removal, which is the pattern
    # visible in the model log (catalog versions 3, 4, and 5).
    registry.cards = [registry.cards[0]]
    await reloaded_rail.before_model_call(ctx)
    removed = await manager.sync_to_context(context, session.session_id)
    assert removed is not None
    assert "mail_search" in removed.content

    session._state.clear()
    final_rail = ProgressiveToolRail(config)
    await final_rail.before_model_call(ctx)
    assert await manager.sync_to_context(context, session.session_id) is None


@pytest.mark.asyncio
async def test_deferred_catalog_recreates_full_snapshot_when_history_has_no_baseline():
    config = DeepAgentConfig(progressive_tool_enabled=True, language="cn")
    rail = ProgressiveToolRail(config)
    registry = _ToolRegistry([_deferred_card("cron_create", "创建定时任务")])
    manager = PromptAttachmentManager(language="cn")
    builder = SystemPromptBuilder(language="cn")
    agent = SimpleNamespace(
        system_prompt_builder=builder,
        ability_manager=registry,
        prompt_attachment_manager=manager,
    )
    session = _AttachmentSession()
    first_context = SessionModelContext(
        "ctx-3",
        session.session_id,
        ContextEngineConfig(),
        history_messages=[],
        processors=[],
    )
    first_ctx = AgentCallbackContext(
        agent=agent,
        inputs=ModelCallInputs(tools=[]),
        session=session,
        context=first_context,
    )
    await rail.before_model_call(first_ctx)
    await manager.sync_to_context(first_context, session.session_id)

    second_context = SessionModelContext(
        "ctx-4",
        session.session_id,
        ContextEngineConfig(),
        history_messages=[],
        processors=[],
    )
    second_ctx = AgentCallbackContext(
        agent=agent,
        inputs=ModelCallInputs(tools=[]),
        session=session,
        context=second_context,
    )
    await rail.before_model_call(second_ctx)
    recovered = await manager.sync_to_context(second_context, session.session_id)

    assert recovered is not None
    assert "目录版本" in recovered.content
    assert "目录版本：1" in recovered.content
    assert "cron_create" in recovered.content
    assert "新增" not in recovered.content

    # Rebuilding the full snapshot because a context has no baseline does
    # not mean that the deferred directory itself changed.
    third_context = SessionModelContext(
        "ctx-5",
        session.session_id,
        ContextEngineConfig(),
        history_messages=[],
        processors=[],
    )
    third_ctx = AgentCallbackContext(
        agent=agent,
        inputs=ModelCallInputs(tools=[]),
        session=session,
        context=third_context,
    )
    await rail.before_model_call(third_ctx)
    recovered_again = await manager.sync_to_context(third_context, session.session_id)
    assert recovered_again is not None
    assert "目录版本：1" in recovered_again.content


class _PathExpandingSession(_AttachmentSession):
    """Session state that applies the real nested-path expansion."""

    def get_state(self, key):
        from openjiuwen.core.session.utils import get_by_schema

        return get_by_schema(key, self._state)

    def update_state(self, updates):
        from openjiuwen.core.session.utils import update_dict

        update_dict(updates, self._state)


class _ExecutableRegistry(_ToolRegistry):
    def get(self, name):
        return next((card for card in self.cards if card.name == name), None)

    async def execute(self, **_kwargs):
        return [
            (
                SimpleNamespace(success=True, data={"ok": True}),
                SimpleNamespace(content="ok"),
            )
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("registered", [True, False], ids=["deferred", "unknown"])
async def test_rejected_tool_call_has_explicit_failure(registered):
    name = "agent_memory_conclude"
    cards = [_deferred_card(name, "Remember a fact")] if registered else []
    rail = ProgressiveToolRail(DeepAgentConfig(progressive_tool_enabled=True))
    ctx = AgentCallbackContext(
        agent=SimpleNamespace(ability_manager=_ExecutableRegistry(cards)),
        inputs=ToolCallInputs(tool_name=name, tool_call=SimpleNamespace(id="rejected-1")),
        session=_FakeSession(),
    )

    await rail.before_tool_call(ctx)

    assert ctx.extra["_skip_tool"] is True
    assert ctx.inputs.tool_result["success"] is False
    assert name in ctx.inputs.tool_result["error"]
    assert ctx.inputs.tool_msg.content == ctx.inputs.tool_result["error"]
    assert ctx.inputs.tool_msg.tool_call_id == "rejected-1"


@pytest.mark.asyncio
async def test_direct_tool_call_is_not_rejected():
    card = ToolCard(id="direct", name="direct", description="Direct tool")
    rail = ProgressiveToolRail(DeepAgentConfig(progressive_tool_enabled=True))
    ctx = AgentCallbackContext(
        agent=SimpleNamespace(ability_manager=_ExecutableRegistry([card])),
        inputs=ToolCallInputs(tool_name=card.name),
        session=_FakeSession(),
    )

    await rail.before_tool_call(ctx)

    assert not ctx.extra.get("_skip_tool")
    assert ctx.inputs.tool_result is None


def test_legacy_expanded_catalog_names_are_dropped():
    """Legacy state stores dotted names as nested dicts; keep only real entries."""

    normalized = ProgressiveToolRail._normalize_deferred_catalog({
        "mcp_tencent-docs_manage": {"folder_list": "列出目录"},
        "cron_create": "创建定时任务",
    })

    assert normalized == {"cron_create": "创建定时任务"}


@pytest.mark.asyncio
async def test_dotted_tool_name_stays_callable_after_search():
    """A tool named ``manage.folder_list`` must keep its full authorization key."""

    config = DeepAgentConfig(progressive_tool_enabled=True, language="cn")
    rail = ProgressiveToolRail(config)
    name = "mcp_tencent-docs_manage.folder_list"
    registry = _ExecutableRegistry([_deferred_card(name, "列出目录")])
    rail._tool_search_registry = registry
    session = _PathExpandingSession()

    await rail._search_tools(query=name, limit=1, session=session)

    assert name in rail._get_discovered_tools(session)
    assert name in (rail._get_discovered_tool_fingerprints(session) or {})

    callback_context = SimpleNamespace(
        agent=SimpleNamespace(ability_manager=registry),
        inputs=SimpleNamespace(tool_call=SimpleNamespace(id="call-1")),
        extra={},
    )
    output = await rail._call_discovered_tool(name, {}, session, callback_context)

    assert output.success is True


@pytest.mark.asyncio
async def test_dotted_tool_name_catalog_is_stable_between_turns():
    """Dotted names must not produce a bogus catalog delta on every turn."""

    config = DeepAgentConfig(progressive_tool_enabled=True, language="cn")
    registry = _ToolRegistry(
        [_deferred_card("mcp_tencent-docs_manage.folder_list", "列出目录")]
    )
    manager = PromptAttachmentManager(language="cn")
    builder = SystemPromptBuilder(language="cn")
    agent = SimpleNamespace(
        system_prompt_builder=builder,
        ability_manager=registry,
        prompt_attachment_manager=manager,
    )
    session = _PathExpandingSession()
    context = SessionModelContext(
        "ctx-dotted",
        session.session_id,
        ContextEngineConfig(),
        history_messages=[],
        processors=[],
    )
    ctx = AgentCallbackContext(
        agent=agent,
        inputs=ModelCallInputs(tools=[]),
        session=session,
        context=context,
    )

    rail = ProgressiveToolRail(config)
    await rail.before_model_call(ctx)
    await manager.add_section(
        session_id=session.session_id,
        section="runtime",
        kind="runtime",
        source="test.runtime",
        content="runtime state",
    )
    assert await manager.sync_to_context(context, session.session_id) is not None

    from openjiuwen.harness.rails.progressive_tool_rail import (
        _DEFERRED_TOOL_CATALOG_STATE_KEY,
        _decode_name_map,
    )

    stored = _decode_name_map(session.get_state(_DEFERRED_TOOL_CATALOG_STATE_KEY))
    assert stored["tools"]["mcp_tencent-docs_manage.folder_list"] == "列出目录"

    await rail.before_model_call(ctx)

    assert await manager.sync_to_context(context, session.session_id) is None
