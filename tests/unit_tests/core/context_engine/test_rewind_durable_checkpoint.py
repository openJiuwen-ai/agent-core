# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from openjiuwen.core.context_engine import ContextEngine, ContextEngineConfig
from openjiuwen.core.context_engine.processor.forked.compressor.dialogue_compressor import (
    DialogueCompressor,
    DialogueCompressorConfig,
)
from openjiuwen.core.context_engine.processor.base import ContextEvent
from openjiuwen.core.foundation.llm import UserMessage
from openjiuwen.harness.rails.context_engineer.context_processor_rail import ContextProcessorRail
from openjiuwen.core.single_agent.agents.react_agent import ReActAgent, ReActAgentConfig
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
from openjiuwen.core.single_agent.schema.agent_card import AgentCard


class _PassiveCompressor(DialogueCompressor):
    async def trigger_get_context_window(self, context, context_window, **kwargs):
        return True

    async def on_get_context_window(self, context, context_window, **kwargs):
        context.set_messages([UserMessage(content="compressed")])
        context_window.context_messages = context.get_messages()
        return ContextEvent(event_type=self.processor_type()), context_window


@pytest.mark.asyncio
async def test_passive_compression_saves_actual_context_before_commit(monkeypatch):
    session = MagicMock()
    session.get_state.return_value = None
    session.update_state = MagicMock()
    session.commit = AsyncMock()
    monkeypatch.setattr("openjiuwen.core.context_engine.context.context.time.time", lambda: 1700000000.0)
    engine = ContextEngine(ContextEngineConfig(), history_flush=AsyncMock(return_value=True))
    context = await engine.create_context(session=session, history_messages=[UserMessage(content="old")])
    context._processors = [_PassiveCompressor(DialogueCompressorConfig())]

    window = await context.get_context_window()

    assert window.get_messages()[0].content == "compressed"
    saved = next(call.args[0]["context"] for call in session.update_state.call_args_list if call.args[0].get("context"))
    assert saved["default_context_id"]["messages"][0].content == "compressed"
    session.update_state.assert_any_call({"_last_committed_history_timestamp": 1700000000.0})
    session.commit.assert_awaited_once()


def test_context_rail_injects_and_clears_history_flush():
    flush = AsyncMock(return_value=True)
    engine = ContextEngine(ContextEngineConfig())
    engine.set_history_flush = MagicMock()
    agent = SimpleNamespace(react_agent=SimpleNamespace(_config=SimpleNamespace(), context_engine=engine))
    rail = ContextProcessorRail(preset=False, history_flush=flush)
    rail._merge_processors = MagicMock(return_value=[])

    rail.init(agent)
    rail.uninit(agent)

    engine.set_history_flush.assert_any_call(flush)
    engine.set_history_flush.assert_called_with()


@pytest.mark.asyncio
async def test_passive_compression_commit_failure_does_not_break_window():
    session = MagicMock()
    session.get_state.return_value = None
    session.update_state = MagicMock()
    session.commit = AsyncMock(side_effect=RuntimeError("checkpoint unavailable"))
    engine = ContextEngine(ContextEngineConfig(), history_flush=AsyncMock(return_value=True))
    context = await engine.create_context(session=session, history_messages=[UserMessage(content="old")])
    context._processors = [_PassiveCompressor(DialogueCompressorConfig())]

    window = await context.get_context_window()

    assert window.get_messages()[0].content == "compressed"
    assert not context._processor_lock.locked()


@pytest.mark.asyncio
async def test_passive_compression_does_not_advance_cursor_when_history_flush_fails():
    session = MagicMock()
    session.get_state.return_value = None
    session.update_state = MagicMock()
    session.commit = AsyncMock()
    engine = ContextEngine(ContextEngineConfig())
    engine._history_flush = AsyncMock(return_value=False)
    context = await engine.create_context(session=session, history_messages=[UserMessage(content="old")])
    context._processors = [_PassiveCompressor(DialogueCompressorConfig())]

    await context.get_context_window()

    assert all("_last_committed_history_timestamp" not in call.args[0] for call in session.update_state.call_args_list)
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("history_flush", [None, AsyncMock(return_value=False)])
async def test_iteration_checkpoint_requires_durable_history(history_flush):
    session = SimpleNamespace(update_state=MagicMock(), commit=AsyncMock())
    context = SimpleNamespace(history_flush=history_flush)
    agent = SimpleNamespace(context_engine=SimpleNamespace(save_contexts=AsyncMock()))
    rail = ContextProcessorRail()

    await rail.after_react_iteration(AgentCallbackContext(agent=agent, session=session, context=context))

    agent.context_engine.save_contexts.assert_not_awaited()
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_iteration_checkpoint_saves_context_and_cursor():
    session = SimpleNamespace(update_state=MagicMock(), commit=AsyncMock())
    context = SimpleNamespace(history_flush=AsyncMock(return_value=True))
    agent = SimpleNamespace(context_engine=SimpleNamespace(save_contexts=AsyncMock()))
    rail = ContextProcessorRail()

    await rail.after_react_iteration(AgentCallbackContext(agent=agent, session=session, context=context))

    agent.context_engine.save_contexts.assert_awaited_once_with(session)
    assert "_last_committed_history_timestamp" in session.update_state.call_args.args[0]
    session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_passive_compression_without_flush_does_not_commit():
    session = MagicMock()
    session.get_state.return_value = None
    session.commit = AsyncMock()
    engine = ContextEngine(ContextEngineConfig())
    context = await engine.create_context(session=session, history_messages=[UserMessage(content="old")])
    context._processors = [_PassiveCompressor(DialogueCompressorConfig())]

    await context.get_context_window()

    session.update_state.assert_not_called()
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_passive_compression_preserves_sibling_contexts():
    session = MagicMock()
    session.get_state.return_value = None
    session.get_session_id.return_value = "session-1"
    engine = ContextEngine(ContextEngineConfig(), history_flush=AsyncMock(return_value=True))
    context = await engine.create_context(session=session, history_messages=[UserMessage(content="old")])
    await engine.create_context(
        context_id="workflow",
        session=session,
        history_messages=[UserMessage(content="workflow")],
    )
    context._processors = [_PassiveCompressor(DialogueCompressorConfig())]

    await context.get_context_window()

    saved = next(
        call.args[0]["context"]
        for call in session.update_state.call_args_list
        if call.args[0].get("context")
    )
    assert set(saved) == {"default_context_id", "workflow"}
    assert saved["workflow"]["messages"][0].content == "workflow"


@pytest.mark.asyncio
async def test_cancelling_flush_does_not_emit_second_terminal_state():
    flush_started = asyncio.Event()

    async def flush():
        flush_started.set()
        await asyncio.Event().wait()

    session = MagicMock()
    session.get_state.return_value = None
    engine = ContextEngine(ContextEngineConfig(), history_flush=flush)
    context = await engine.create_context(session=session, history_messages=[UserMessage(content="old")])
    context._processors = [_PassiveCompressor(DialogueCompressorConfig())]
    context._build_and_emit_processor_cancelled_state = AsyncMock()

    task = asyncio.create_task(context.get_context_window())
    await flush_started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    context._build_and_emit_processor_cancelled_state.assert_not_awaited()


@pytest.mark.asyncio
async def test_react_agent_preserves_history_flush_when_rebuilding_engine():
    agent = ReActAgent(card=AgentCard(name="test", id="test"))
    flush = AsyncMock(return_value=True)
    agent.context_engine.set_history_flush(flush)
    old_engine = agent.context_engine
    config = ReActAgentConfig()
    config.context_engine_config.default_window_message_num = 1

    agent.configure(config)

    assert agent.context_engine is not old_engine
    assert agent.context_engine.get_history_flush() is flush
    context = await agent.context_engine.create_context()
    assert context.history_flush is flush
