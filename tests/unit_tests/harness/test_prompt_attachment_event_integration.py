# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Prompt attachment event integration at the context-history boundary."""

import asyncio
from dataclasses import replace

import pytest

from openjiuwen.core.context_engine.context.context import SessionModelContext
from openjiuwen.core.context_engine.processor.forked.compressor.base import find_last_real_user_message_index
from openjiuwen.core.context_engine.schema.config import ContextEngineConfig
from openjiuwen.core.events import Event, EventHandlerOps, ExtensionEventBus
from openjiuwen.core.events.builtins.event_types.prompt_attachment import (
    PROMPT_ATTACHMENT,
    PromptAttachmentInput,
    PromptAttachmentOutput,
)
from openjiuwen.core.events.event_next import EventNext
from openjiuwen.core.events.types import OPS_BUILD_EVENT_TYPE, HandlerLevel
from openjiuwen.core.foundation.llm import AssistantMessage, SystemMessage, UserMessage
from openjiuwen.core.session.agent import Session
from openjiuwen.core.single_agent.agents.react_agent import ReActAgent
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.harness.deep_agent import DeepAgent
from openjiuwen.harness.prompts.prompt_attachment_manager import (
    PROMPT_ATTACHMENT_HISTORY_METADATA_KEY,
    PromptAttachmentKind,
    PromptAttachmentManager,
)
from openjiuwen.harness.schema.build_context import BuildContext, extension_bus
from openjiuwen.harness.schema.deep_agent_spec import DeepAgentSpec


@pytest.mark.asyncio
@pytest.mark.parametrize("retain_partial_batch", [False, True])
async def test_grouped_prompt_attachments_follow_query_and_recover_current_sections(retain_partial_batch: bool):
    manager = PromptAttachmentManager(group_after_user_message=True)
    agent = ReActAgent(AgentCard(id="agent-1", name="agent-1"))
    agent.prompt_attachment_manager = manager
    context = SessionModelContext("context-1", "session-1", ContextEngineConfig(), history_messages=[], processors=[])
    callback_context = AgentCallbackContext(
        agent=agent, session=Session(session_id="session-1"), context=context,
    )

    async def register(section: str, kind: PromptAttachmentKind):
        await manager.add_section(session_id="session-1", section=section, content=section, kind=kind, source="test")

    await register("runtime.paths", PromptAttachmentKind.RUNTIME)
    await register("project_memory", PromptAttachmentKind.MEMORY)
    await register("skills.catalog", PromptAttachmentKind.SKILL)
    await agent._admit_user_message(callback_context, context, ["query"], source="query")
    assert [message.content for message in context.get_messages()] == ["query"]

    await register("progressive_deferred_tools", PromptAttachmentKind.TOOL)
    await agent._sync_prompt_attachments(callback_context, context)
    system = SystemMessage(content="system prompt")
    window = await context.get_context_window(system_messages=[system])
    request_messages = window.get_messages()
    system_message, query, project, runtime, capabilities = request_messages
    assert system_message == system
    assert [message.role for message in request_messages] == ["system", "user", "user", "user", "user"]
    assert find_last_real_user_message_index(request_messages) == 1
    assert query.content == "query"
    assert "project_memory" in project.content
    assert "runtime.paths" in runtime.content
    assert "skills.catalog" in capabilities.content and "progressive_deferred_tools" in capabilities.content
    assert all("<system-reminder>" in message.content for message in (project, runtime, capabilities))
    assert await manager.sync_to_context(context, "session-1") is None

    await context.add_messages(AssistantMessage(content="reply"))
    await register("runtime.setting", PromptAttachmentKind.RUNTIME)
    await agent._admit_user_message(callback_context, context, ["next query"], source="query")
    assert context.get_messages()[-1].content == "next query"
    await agent._sync_prompt_attachments(callback_context, context)
    assert context.get_messages()[-2].content == "next query"
    delta = context.get_messages()[-1]
    assert "runtime.setting" in delta.content and "skills.catalog" not in delta.content

    # Simulate compression dropping all or part of the grouped batch.
    await manager.clear_section(session_id="session-1", section="progressive_deferred_tools")
    history = [query, capabilities] if retain_partial_batch else [query]
    restored = SessionModelContext(
        "context-2", "session-1", ContextEngineConfig(), history_messages=history, processors=[],
    )
    assert not manager.has_history_snapshot(restored, "session-1")
    await manager.sync_to_context(restored, "session-1")
    project, runtime, capabilities = restored.get_messages(with_history=True)[len(history):]
    assert "project_memory" in project.content
    assert "runtime.paths" in runtime.content and "runtime.setting" in runtime.content
    assert "skills.catalog" in capabilities.content
    assert "progressive_deferred_tools" not in capabilities.content
    assert await manager.sync_to_context(restored, "session-1") is None


async def _built_bus() -> ExtensionEventBus:
    bus = ExtensionEventBus()
    await bus.trigger(Event(OPS_BUILD_EVENT_TYPE, None))
    return bus


@pytest.mark.asyncio
async def test_compaction_recovery_accepts_an_attachment_hook_that_omits_every_section():
    async def omit(event, ops, event_next):
        return PromptAttachmentOutput(text=None)

    manager = PromptAttachmentManager(group_after_user_message=True)
    context = _context()
    await manager.add_section(
        session_id="session-1", section="paths", kind=PromptAttachmentKind.RUNTIME,
        source="test", content="previously visible context",
    )
    assert await manager.sync_to_context(context, "session-1") is not None
    bus = ExtensionEventBus()
    bus.register_event_handler(PROMPT_ATTACHMENT, omit, {})
    await bus.trigger(Event(OPS_BUILD_EVENT_TYPE, None))
    manager.event_bus = bus

    context.summary_compaction_id = "after-compaction"
    assert await manager.needs_compaction_recovery(context, "session-1")
    assert await manager.sync_to_context(context, "session-1") is None
    mutator = manager.build_model_window_mutator(
        session_id="session-1", model_client_config=None, track_compaction=True,
    )
    window = await context.get_context_window(window_mutators=[mutator])
    assert [message.content for message in window.get_messages()] == ["query"]
    assert not await manager.needs_compaction_recovery(context, "session-1", window=window)


def _context() -> SessionModelContext:
    return SessionModelContext(
        "context-1",
        "session-1",
        ContextEngineConfig(),
        history_messages=[UserMessage(content="query")],
        processors=[],
    )


@pytest.mark.asyncio
async def test_attachment_events_run_concurrently_before_history_write_and_preserve_order() -> None:
    started: list[str] = []
    all_started = asyncio.Event()
    release = asyncio.Event()

    async def rewrite(
        event: Event,
        ops: EventHandlerOps | None,
        event_next: EventNext,
    ) -> PromptAttachmentOutput:
        del ops
        event_input = event.event_input
        assert isinstance(event_input, PromptAttachmentInput)
        assert event_input.agent_id is None
        started.append(str(event_input.detail["section"]))
        if len(started) == 2:
            all_started.set()
        await release.wait()
        return await event_next(
            Event(PROMPT_ATTACHMENT, replace(event_input, text=f"rewritten {event_input.text}"))
        )

    bus = ExtensionEventBus()
    bus.register_event_handler(PROMPT_ATTACHMENT, rewrite, {}, HandlerLevel.USER)
    await bus.trigger(Event(OPS_BUILD_EVENT_TYPE, None))

    manager = PromptAttachmentManager(event_bus=bus)
    await manager.add_section(
        session_id="session-1",
        section="first",
        content="one",
        kind=PromptAttachmentKind.TEXT,
        source="test",
        priority=10,
    )
    await manager.add_section(
        session_id="session-1",
        section="second",
        content="two",
        kind=PromptAttachmentKind.MEMORY,
        source="test",
        priority=20,
    )
    context = _context()

    sync_task = asyncio.create_task(manager.sync_to_context(context, "session-1"))
    await asyncio.wait_for(all_started.wait(), timeout=1)
    assert len(context.get_messages()) == 1

    release.set()
    message = await sync_task

    assert message is not None
    assert started == ["first", "second"]
    assert message.content.index("rewritten one") < message.content.index("rewritten two")
    assert len(context.get_messages()) == 2


@pytest.mark.asyncio
async def test_attachment_event_rewrite_uses_history_and_hashes_original_state() -> None:
    calls: list[str] = []

    async def rewrite(
        event: Event,
        ops: EventHandlerOps | None,
        event_next: EventNext,
    ) -> PromptAttachmentOutput:
        del ops
        event_input = event.event_input
        assert isinstance(event_input, PromptAttachmentInput)
        calls.append(str(event_input.detail["section"]))
        return await event_next(
            Event(PROMPT_ATTACHMENT, replace(event_input, text=f"extension:{event_input.text}"))
        )

    bus = ExtensionEventBus()
    bus.register_event_handler(PROMPT_ATTACHMENT, rewrite, {})
    await bus.trigger(Event(OPS_BUILD_EVENT_TYPE, None))

    manager = PromptAttachmentManager(event_bus=bus)
    await manager.add_section(
        session_id="session-1",
        section="memory",
        content="original",
        kind=PromptAttachmentKind.MEMORY,
        source="test",
    )
    context = _context()

    snapshot = await manager.sync_to_context(context, "session-1")
    assert snapshot is not None
    assert "extension:original" in snapshot.content
    assert snapshot.metadata[PROMPT_ATTACHMENT_HISTORY_METADATA_KEY] is True

    assert await manager.sync_to_context(context, "session-1") is None
    assert calls == ["memory"]

    await manager.clear_section(session_id="session-1", section="memory")
    removal = await manager.sync_to_context(context, "session-1")
    assert removal is not None
    assert calls == ["memory"]


@pytest.mark.asyncio
async def test_attachment_event_failure_and_omission_are_isolated_per_attachment() -> None:
    calls: list[str] = []

    async def handle(
        event: Event,
        ops: EventHandlerOps | None,
        event_next: EventNext,
    ) -> PromptAttachmentOutput:
        del ops
        event_input = event.event_input
        assert isinstance(event_input, PromptAttachmentInput)
        section = str(event_input.detail["section"])
        calls.append(section)
        if section == "omit":
            return PromptAttachmentOutput(text=None)
        if section == "fail":
            raise RuntimeError("extension failure")
        return await event_next(event)

    bus = ExtensionEventBus()
    bus.register_event_handler(PROMPT_ATTACHMENT, handle, {})
    await bus.trigger(Event(OPS_BUILD_EVENT_TYPE, None))

    manager = PromptAttachmentManager(event_bus=bus)
    for section, content in (("keep", "kept"), ("fail", "fallback"), ("omit", "hidden")):
        await manager.add_section(
            session_id="session-1",
            section=section,
            content=content,
            kind=PromptAttachmentKind.TEXT,
            source="test",
        )
    context = _context()

    message = await manager.sync_to_context(context, "session-1")

    assert message is not None
    assert "kept" in message.content
    assert "fallback" in message.content
    assert "hidden" not in message.content
    assert calls == ["fail", "keep", "omit"]


@pytest.mark.asyncio
async def test_attachment_event_cancellation_propagates_before_history_write() -> None:
    started = asyncio.Event()
    hold = asyncio.Event()

    async def wait_for_cancel(
        event: Event,
        ops: EventHandlerOps | None,
        event_next: EventNext,
    ) -> PromptAttachmentOutput:
        del event, ops, event_next
        started.set()
        await hold.wait()
        raise AssertionError("cancelled attachment event resumed unexpectedly")

    bus = ExtensionEventBus()
    bus.register_event_handler(PROMPT_ATTACHMENT, wait_for_cancel, {})
    await bus.trigger(Event(OPS_BUILD_EVENT_TYPE, None))

    manager = PromptAttachmentManager(event_bus=bus)
    await manager.add_section(
        session_id="session-1",
        section="cancelled",
        content="content",
        kind=PromptAttachmentKind.TEXT,
        source="test",
    )
    context = _context()

    sync_task = asyncio.create_task(manager.sync_to_context(context, "session-1"))
    await asyncio.wait_for(started.wait(), timeout=1)
    sync_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await sync_task
    assert len(context.get_messages()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("agent_id", ["agent-1", None, ""])
async def test_react_agent_attachment_sync_preserves_optional_session_identity(agent_id: str | None) -> None:
    event_calls: list[tuple[str, str | None, str | None]] = []

    async def observe(
        event: Event,
        ops: EventHandlerOps | None,
        event_next: EventNext,
    ) -> PromptAttachmentOutput:
        assert ops is not None and ops.session_context is not None
        event_input = event.event_input
        assert isinstance(event_input, PromptAttachmentInput)
        event_calls.append((ops.session_context.session_id, ops.session_context.agent_id, event_input.agent_id))
        return await event_next(event)

    bus = ExtensionEventBus()
    bus.register_event_handler(PROMPT_ATTACHMENT, observe, {})
    await bus.trigger(Event(OPS_BUILD_EVENT_TYPE, None))

    manager = PromptAttachmentManager(event_bus=bus)
    await manager.add_section(
        session_id="session-1",
        section="runtime",
        content="team attachment",
        kind=PromptAttachmentKind.TEXT,
        source="test",
    )
    agent = ReActAgent(AgentCard(id=agent_id if agent_id is not None else "agent-1", name="agent-1"))
    agent.prompt_attachment_manager = manager
    context = _context()
    callback_context = AgentCallbackContext(
        agent=agent,
        session=Session(session_id="session-1", card=agent.card if agent_id is not None else None),
        context=context,
    )

    await agent._sync_prompt_attachments(callback_context, context)

    messages = context.get_messages()
    assert len(messages) == 2
    assert "team attachment" in messages[-1].content
    assert event_calls == [("session-1", agent_id or None, agent_id or None)]


@pytest.mark.asyncio
async def test_attachment_manager_normalizes_empty_agent_id() -> None:
    event_calls: list[tuple[str, str | None, str | None]] = []

    async def observe(
        event: Event,
        ops: EventHandlerOps | None,
        event_next: EventNext,
    ) -> PromptAttachmentOutput:
        assert ops is not None and ops.session_context is not None
        event_input = event.event_input
        assert isinstance(event_input, PromptAttachmentInput)
        event_calls.append((ops.session_context.session_id, ops.session_context.agent_id, event_input.agent_id))
        return await event_next(event)

    bus = ExtensionEventBus()
    bus.register_event_handler(PROMPT_ATTACHMENT, observe, {})
    await bus.trigger(Event(OPS_BUILD_EVENT_TYPE, None))

    manager = PromptAttachmentManager(event_bus=bus)
    await manager.add_section(
        session_id="session-1",
        section="runtime",
        content="team attachment",
        kind=PromptAttachmentKind.TEXT,
        source="test",
    )

    await manager.sync_to_context(_context(), "session-1", agent_id="")

    assert event_calls == [("session-1", None, None)]


def test_deep_agent_receives_prompt_attachment_bus_explicitly() -> None:
    bus = ExtensionEventBus()

    agent = DeepAgent(AgentCard(id="agent-1", name="agent-1"), extension_bus=bus)

    assert agent.prompt_attachment_manager.event_bus is bus
    agent.set_extension_bus(None)
    assert agent.prompt_attachment_manager.event_bus is None


def test_build_context_passes_bus_through_deep_agent_spec() -> None:
    bus = ExtensionEventBus()
    context = BuildContext(extension_bus=bus)

    assert extension_bus(context.derive()) is bus
    parts = DeepAgentSpec(enable_sys_operation=False).resolve_parts(context)

    assert parts.extension_bus is bus
    assert "extension_bus" not in DeepAgentSpec(enable_sys_operation=False).model_dump()
