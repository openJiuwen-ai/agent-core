from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from openjiuwen.core.context_engine.base import ContextWindow
from openjiuwen.core.context_engine.context.session_memory_manager import SessionMemoryConfig, SessionMemoryManager
from openjiuwen.core.context_engine.processor.forked.compressor.recall.retriever import (
    recall_compressed_context,
)
from openjiuwen.core.context_engine.processor.forked.compressor.session_memory_agent import (
    SessionMemoryAbilityManager,
    SessionMemoryAgent,
)
from openjiuwen.core.context_engine.processor.forked.compressor.session_memory_compressor import (
    SessionMemoryCompressor,
    SessionMemoryCompressorConfig,
)
from openjiuwen.core.context_engine.processor.forked.compressor.support.compression_executor import (
    CompressionExecutor,
    CompressionRequest,
)
from openjiuwen.core.context_engine.processor.forked.compressor.support.forked_agent import ForkedAgent
from openjiuwen.core.context_engine.schema.config import CompressionRecallConfig
from openjiuwen.core.foundation.llm import (
    AssistantMessage,
    ModelClientConfig,
    ModelRequestConfig,
    ToolCall,
    UserMessage,
)
from openjiuwen.core.foundation.tool import ToolInfo


def test_forked_agent_inherits_compression_executor():
    assert issubclass(ForkedAgent, CompressionExecutor)


def test_session_memory_threshold_defaults_are_independent():
    assert SessionMemoryConfig().update_trigger_context_ratio == 0.7
    assert SessionMemoryCompressorConfig().trigger_context_ratio == 0.8


class _FixedTokenCounter:
    def __init__(self, value):
        self.value = value

    def count_messages(self, messages):
        _ = messages
        return self.value


def test_session_memory_update_uses_ratio_without_tool_call_threshold():
    session_state = {}

    class _Session:
        def get_state(self, key):
            return session_state.get(key)

        def update_state(self, update):
            session_state.update(update)

        def get_session_id(self):
            return "session-1"

    context = SimpleNamespace(
        token_counter=lambda: _FixedTokenCounter(70),
        _context_window_tokens=100,
    )
    window = ContextWindow(context_messages=[UserMessage(content="request"), AssistantMessage(content="response")])
    manager = SessionMemoryManager(SessionMemoryConfig())

    assert manager.should_update(_Session(), context, window) is True


def test_session_memory_processor_uses_independent_ratio_threshold(tmp_path):
    notes_path = tmp_path / "session_context.md"
    notes_path.write_text("# Current State\nworking", encoding="utf-8")
    session = SimpleNamespace(
        get_state=lambda key: (
            {
                "memory_path": str(notes_path),
                "notes_upto_message_id": "m1",
            }
            if key == "__session_memory__"
            else None
        ),
    )
    context = SimpleNamespace(
        get_session_ref=lambda: session,
        set_messages=lambda messages: None,
        token_counter=lambda: _FixedTokenCounter(79),
        _context_window_tokens=100,
    )
    messages = [
        UserMessage(content="old", metadata={"context_message_id": "m1"}),
        UserMessage(content="new", metadata={"context_message_id": "m2"}),
    ]
    window = ContextWindow(context_messages=messages)
    processor = SessionMemoryCompressor(
        SessionMemoryCompressorConfig(enabled=True, session_memory_path=str(notes_path))
    )

    assert processor._context_reaches_threshold(context, window) is False
    context.token_counter = lambda: _FixedTokenCounter(80)
    assert processor._context_reaches_threshold(context, window) is True


def test_build_context_messages_does_not_duplicate_agent_prompt():
    request = CompressionRequest(
        prompt="update notes",
        system_messages=[UserMessage(content="system-like")],
        context_messages=[UserMessage(content="history")],
    )

    context_messages = CompressionExecutor.build_context_messages(request)

    assert [message.content for message in context_messages] == ["system-like", "history"]
    assert [message.content for message in CompressionExecutor.build_messages(request)] == [
        "system-like",
        "history",
        "update notes",
    ]


@pytest.mark.asyncio
async def test_session_memory_manager_preserves_model_tools_and_rejects_other_tools(tmp_path):
    manager = SessionMemoryAbilityManager(owner_id="session-memory")
    tools = [
        ToolInfo(name="read_file", description="read", parameters={}),
        ToolInfo(name="edit_file", description="edit", parameters={}),
    ]
    manager.set_model_tools(tools)
    manager.set_allowed_notes_path(tmp_path / "pending.md")

    assert await manager.list_tool_info() == tools

    rejected_call = ToolCall(
        id="call-read",
        type="function",
        name="read_file",
        arguments='{"file_path": "anything"}',
    )
    results = await manager.execute(
        ctx=None,
        tool_call=rejected_call,
        session=None,
    )

    assert len(results) == 1
    assert results[0][1].tool_call_id == "call-read"
    assert "Only edit_file" in results[0][1].content
    assert manager.rejected_tool_calls[0]["name"] == "read_file"

    second_call = ToolCall(
        id="call-other",
        type="function",
        name="write_file",
        arguments="{}",
    )
    ordered = await manager.execute(ctx=None, tool_call=[rejected_call, second_call], session=None)
    assert [item[1].tool_call_id for item in ordered] == ["call-read", "call-other"]


@pytest.mark.asyncio
async def test_session_memory_manager_rejects_edit_outside_pending_file(tmp_path):
    manager = SessionMemoryAbilityManager(owner_id="session-memory")
    manager.set_allowed_notes_path(tmp_path / "pending.md")
    call = ToolCall(
        id="call-edit",
        type="function",
        name="edit_file",
        arguments='{"file_path": "other.md", "old_string": "a", "new_string": "b"}',
    )

    results = await manager.execute(ctx=None, tool_call=call, session=None)

    assert len(results) == 1
    assert "pending notes file" in results[0][1].content


@pytest.mark.asyncio
async def test_session_memory_compressor_renders_committed_notes(tmp_path):
    notes_path = tmp_path / "session_context.md"
    notes_path.write_text("# Current State\nworking", encoding="utf-8")
    session = SimpleNamespace(
        get_state=lambda key: (
            {
                "memory_path": str(notes_path),
                "notes_upto_message_id": "m1",
            }
            if key == "__session_memory__"
            else None
        ),
    )
    context = SimpleNamespace(
        get_session_ref=lambda: session,
        set_messages=lambda messages: None,
        _context_window_tokens=1,
    )
    messages = [
        UserMessage(content="old context padding here", metadata={"context_message_id": "m1"}),
        UserMessage(content="new", metadata={"context_message_id": "m2"}),
    ]
    window = ContextWindow(context_messages=messages)
    processor = SessionMemoryCompressor(
        SessionMemoryCompressorConfig(enabled=True, session_memory_path=str(notes_path))
    )

    event, updated = await processor.on_get_context_window(context, window)

    assert event is not None
    assert len(updated.context_messages) == 2
    assert updated.context_messages[0].content.startswith("<memory_block_session>")
    assert updated.context_messages[1].content == "new"


def _recall_test_context(tmp_path, notes_path, *, recall_enabled: bool):
    session = SimpleNamespace(
        get_state=lambda key: (
            {
                "memory_path": str(notes_path),
                "notes_upto_message_id": "m2",
            }
            if key == "__session_memory__"
            else None
        ),
    )
    return SimpleNamespace(
        get_session_ref=lambda: session,
        set_messages=lambda messages: None,
        _context_window_tokens=1,
        workspace_dir=lambda: str(tmp_path),
        session_id=lambda: "session-1",
        context_id=lambda: "context-1",
        compression_recall_config=lambda: CompressionRecallConfig(enabled=recall_enabled),
    )


def _recall_test_window():
    return ContextWindow(
        context_messages=[
            UserMessage(content="how should database retries work", metadata={"context_message_id": "m1"}),
            AssistantMessage(content="use exponential backoff", metadata={"context_message_id": "m2"}),
            UserMessage(content="latest question", metadata={"context_message_id": "m3"}),
        ]
    )


@pytest.mark.asyncio
async def test_session_memory_compressor_archives_replaced_messages_for_recall(tmp_path):
    notes_path = tmp_path / "session_context.md"
    notes_path.write_text("# Current State\nworking on database retries", encoding="utf-8")
    context = _recall_test_context(tmp_path, notes_path, recall_enabled=True)
    processor = SessionMemoryCompressor(
        SessionMemoryCompressorConfig(enabled=True, session_memory_path=str(notes_path))
    )

    event, updated = await processor.on_get_context_window(context, _recall_test_window())

    assert event is not None
    memory_message = updated.context_messages[0]
    marker = re.search(r"\[\[COMPRESSION_RECALL: id=([^\]]+)\]\]", memory_message.content)
    assert marker is not None
    memory_id = marker.group(1)

    archives = list(Path(tmp_path).glob(f"context/*/compression_recall/{memory_id}_*"))
    assert len(archives) == 1
    turns = [json.loads(line) for line in (archives[0] / "turns.jsonl").read_text(encoding="utf-8").splitlines()]
    assert turns[0]["query"] == "how should database retries work"

    result = recall_compressed_context(
        workspace_dir=str(tmp_path),
        session_id="session-1",
        memory_id=memory_id,
        query="database retries backoff",
    )
    assert result["chunks"]


@pytest.mark.asyncio
async def test_session_memory_compressor_skips_archive_when_recall_disabled(tmp_path):
    notes_path = tmp_path / "session_context.md"
    notes_path.write_text("# Current State\nworking on database retries", encoding="utf-8")
    context = _recall_test_context(tmp_path, notes_path, recall_enabled=False)
    processor = SessionMemoryCompressor(
        SessionMemoryCompressorConfig(enabled=True, session_memory_path=str(notes_path))
    )

    event, updated = await processor.on_get_context_window(context, _recall_test_window())

    assert event is not None
    assert "COMPRESSION_RECALL" not in updated.context_messages[0].content
    assert list(Path(tmp_path).glob("context/*/compression_recall/*")) == []


@pytest.mark.asyncio
async def test_session_memory_agent_uses_react_agent_and_preserves_request_tools(tmp_path):
    class FakeModel:
        def __init__(self):
            self.calls = []

        async def invoke(self, **kwargs):
            self.calls.append(kwargs)
            return AssistantMessage(content="done", tool_calls=[])

    model = FakeModel()
    agent = SessionMemoryAgent(
        model,
        model_config=ModelRequestConfig(model_name="fake"),
        model_client_config=ModelClientConfig(
            client_provider="openai",
            api_key="test",
            api_base="http://localhost",
        ),
        workspace_root=tmp_path,
    )
    tools = [
        ToolInfo(name="read_file", description="read", parameters={}),
        ToolInfo(name="edit_file", description="edit", parameters={}),
    ]
    agent.configure_request(tools=tools, allowed_notes_path=tmp_path / "pending.md")

    result = await agent.invoke(
        CompressionRequest(
            prompt="update the notes",
            context_messages=[UserMessage(content="history")],
            tools=tools,
        )
    )

    assert result.response["output"] == "done"
    assert [tool.name for tool in model.calls[0]["tools"]] == ["read_file", "edit_file"]
    assert model.calls[0]["messages"][-1].content == "update the notes"


def _model_pair(model_name: str):
    return (
        ModelRequestConfig(model_name=model_name),
        ModelClientConfig(
            model_name=model_name,
            client_provider="openai",
            api_key="k",
            api_base="http://localhost:1",
        ),
    )


def test_session_memory_update_agent_rebinds_to_switched_model():
    from openjiuwen.core.context_engine.context.session_memory_manager import SessionMemoryUpdateAgent

    update_agent = SessionMemoryUpdateAgent(SessionMemoryConfig())
    update_agent.bind_model_defaults(*_model_pair("glm-52"))
    update_agent._agent = object()
    update_agent._direct_model = object()

    update_agent.rebind_model(*_model_pair("dsv41"))

    assert update_agent._config.model.model_name == "dsv41"
    assert update_agent._config.model_client.model_name == "dsv41"
    # Cached agent and direct model were built from the old binding.
    assert update_agent._agent is None
    assert update_agent._direct_model is None
    # bind_model_defaults still keeps an explicit binding and never overwrites.
    update_agent.bind_model_defaults(*_model_pair("glm5.3"))
    assert update_agent._config.model.model_name == "dsv41"


def test_session_memory_update_agent_keeps_caches_when_model_unchanged():
    from openjiuwen.core.context_engine.context.session_memory_manager import SessionMemoryUpdateAgent

    update_agent = SessionMemoryUpdateAgent(SessionMemoryConfig())
    model, client = _model_pair("dsv41")
    update_agent.bind_model_defaults(model, client)
    cached_agent = object()
    update_agent._agent = cached_agent

    # Same live binding (identical objects in production) keeps the caches.
    update_agent.rebind_model(model, client)

    assert update_agent._agent is cached_agent


def test_session_memory_manager_rebinds_shared_config_and_update_agent():
    manager = SessionMemoryManager(SessionMemoryConfig())
    manager.bind_model_defaults(*_model_pair("glm-52"))
    manager._update_agent._agent = object()
    manager._update_agent._direct_model = object()

    manager.rebind_model(*_model_pair("dsv41"))

    assert manager.config.model.model_name == "dsv41"
    assert manager._update_agent._config is manager.config
    assert manager._update_agent._config.model.model_name == "dsv41"
    # The manager and update agent share one config object, so the update
    # agent's change detection must still see the pre-switch binding and drop
    # the caches built from it.
    assert manager._update_agent._agent is None
    assert manager._update_agent._direct_model is None


def test_session_memory_update_agent_rebuilds_caches_on_client_change():
    from openjiuwen.core.context_engine.context.session_memory_manager import SessionMemoryUpdateAgent

    update_agent = SessionMemoryUpdateAgent(SessionMemoryConfig())
    update_agent.bind_model_defaults(*_model_pair("glm-52"))
    update_agent._agent = object()

    model, client = _model_pair("glm-52")
    client.api_key = "other-key"
    update_agent.rebind_model(model, client)

    # Same model name but a different client binding still invalidates caches.
    assert update_agent._agent is None
    assert update_agent._config.model_client is client


def test_context_processor_rail_syncs_session_memory_model_from_live_agent():
    from openjiuwen.harness.rails.context_engineer.context_processor_rail import ContextProcessorRail

    rail = ContextProcessorRail(preset=False)
    rail._session_memory_mgr = SessionMemoryManager(SessionMemoryConfig())
    rail._session_memory_mgr.bind_model_defaults(*_model_pair("glm-52"))
    rail._agent = SimpleNamespace(
        react_agent=SimpleNamespace(_config=SimpleNamespace(model_config_obj=_model_pair("dsv41")[0],
                                                            model_client_config=_model_pair("dsv41")[1]))
    )

    rail._sync_session_memory_model()

    assert rail._session_memory_mgr.config.model.model_name == "dsv41"
    # A repeat call with the same live model must not rebind again.
    rail._memory_model_binding = None
    rail._sync_session_memory_model()
    assert rail._session_memory_mgr.config.model.model_name == "dsv41"


def test_context_processor_rail_syncs_processor_configs_for_new_contexts():
    from openjiuwen.core.context_engine.processor.forked.compressor.session_memory_compressor import (
        SessionMemoryCompressorConfig,
    )
    from openjiuwen.harness.rails.context_engineer.context_processor_rail import ContextProcessorRail

    default_model, default_client = _model_pair("glm-52")
    memory = SessionMemoryConfig()
    memory.model, memory.model_client = default_model, default_client
    compressor_cfg = SessionMemoryCompressorConfig(enabled=True, memory=memory)

    rail = ContextProcessorRail(preset=False)
    rail._all_processors = [("SessionMemoryCompressor", compressor_cfg)]
    rail._default_model_binding = (default_model, default_client)
    rail._session_memory_mgr = SessionMemoryManager(memory)
    rail._session_memory_mgr.bind_model_defaults(default_model, default_client)
    rail._agent = SimpleNamespace(
        react_agent=SimpleNamespace(_config=SimpleNamespace(model_config_obj=_model_pair("dsv41")[0],
                                                            model_client_config=_model_pair("dsv41")[1]))
    )

    rail._sync_session_memory_model()

    assert compressor_cfg.memory.model.model_name == "dsv41"
    assert compressor_cfg.memory.model_client.model_name == "dsv41"


def test_context_processor_rail_keeps_explicit_processor_model_on_switch():
    from openjiuwen.core.context_engine.processor.forked.compressor.session_memory_compressor import (
        SessionMemoryCompressorConfig,
    )
    from openjiuwen.harness.rails.context_engineer.context_processor_rail import ContextProcessorRail

    default_model, default_client = _model_pair("glm-52")
    explicit_model, explicit_client = _model_pair("dsv41")
    memory = SessionMemoryConfig()
    memory.model, memory.model_client = explicit_model, explicit_client
    compressor_cfg = SessionMemoryCompressorConfig(enabled=True, memory=memory)

    rail = ContextProcessorRail(preset=False)
    rail._all_processors = [("SessionMemoryCompressor", compressor_cfg)]
    rail._default_model_binding = (default_model, default_client)
    rail._agent = SimpleNamespace(
        react_agent=SimpleNamespace(_config=SimpleNamespace(model_config_obj=_model_pair("glm5.3")[0],
                                                            model_client_config=_model_pair("glm5.3")[1]))
    )

    rail._sync_session_memory_model()

    # An explicit model binding is a user choice; the session switch must not
    # override it, even when the user's model happens to equal the old or new
    # session model by name.
    assert compressor_cfg.memory.model is explicit_model
    assert compressor_cfg.memory.model_client is explicit_client


def test_context_processor_rail_fills_unset_processor_model_on_switch():
    from openjiuwen.core.context_engine.processor.forked.compressor.session_memory_compressor import (
        SessionMemoryCompressorConfig,
    )
    from openjiuwen.harness.rails.context_engineer.context_processor_rail import ContextProcessorRail

    default_model, default_client = _model_pair("glm-52")
    memory = SessionMemoryConfig()
    compressor_cfg = SessionMemoryCompressorConfig(enabled=True, memory=memory)

    rail = ContextProcessorRail(preset=False)
    rail._all_processors = [("SessionMemoryCompressor", compressor_cfg)]
    rail._default_model_binding = (default_model, default_client)
    rail._session_memory_mgr = SessionMemoryManager(memory)
    rail._agent = SimpleNamespace(
        react_agent=SimpleNamespace(_config=SimpleNamespace(model_config_obj=_model_pair("dsv41")[0],
                                                            model_client_config=_model_pair("dsv41")[1]))
    )

    rail._sync_session_memory_model()

    # Configs with no model at all pick up the switched session model.
    assert compressor_cfg.memory.model.model_name == "dsv41"
    assert compressor_cfg.memory.model_client.model_name == "dsv41"


def test_context_processor_rail_follows_second_switch():
    from openjiuwen.core.context_engine.processor.forked.compressor.session_memory_compressor import (
        SessionMemoryCompressorConfig,
    )
    from openjiuwen.harness.rails.context_engineer.context_processor_rail import ContextProcessorRail

    default_model, default_client = _model_pair("glm-52")
    memory = SessionMemoryConfig()
    compressor_cfg = SessionMemoryCompressorConfig(enabled=True, memory=memory)

    rail = ContextProcessorRail(preset=False)
    rail._all_processors = [("SessionMemoryCompressor", compressor_cfg)]
    rail._default_model_binding = (default_model, default_client)
    rail._session_memory_mgr = SessionMemoryManager(memory)
    rail._session_memory_mgr.bind_model_defaults(default_model, default_client)

    first_model, first_client = _model_pair("dsv41")
    rail._agent = SimpleNamespace(
        react_agent=SimpleNamespace(_config=SimpleNamespace(model_config_obj=first_model,
                                                            model_client_config=first_client))
    )
    rail._sync_session_memory_model()
    assert compressor_cfg.memory.model is first_model

    # A second switch must still propagate: the followed configs now point at
    # the first switched model, which became the de-facto default binding.
    second_model, second_client = _model_pair("glm5.3")
    rail._agent = SimpleNamespace(
        react_agent=SimpleNamespace(_config=SimpleNamespace(model_config_obj=second_model,
                                                            model_client_config=second_client))
    )
    rail._sync_session_memory_model()
    assert compressor_cfg.memory.model is second_model
    assert compressor_cfg.memory.model_client is second_client
    assert rail._session_memory_mgr.config.model is second_model


def test_context_processor_rail_follows_second_switch_without_shared_config():
    """A second switch propagates even when the processor config is not shared.

    ``test_context_processor_rail_follows_second_switch`` keeps the processor
    config and the manager config as one object, so the manager's own
    ``rebind_model`` covers the second switch and hides whether the rail
    advanced ``_default_model_binding``. With two independent configs only that
    advancement can keep the follow-on switch working.
    """
    from openjiuwen.core.context_engine.processor.forked.compressor.session_memory_compressor import (
        SessionMemoryCompressorConfig,
    )
    from openjiuwen.harness.rails.context_engineer.context_processor_rail import ContextProcessorRail

    default_model, default_client = _model_pair("glm-52")
    processor_memory = SessionMemoryConfig()
    compressor_cfg = SessionMemoryCompressorConfig(enabled=True, memory=processor_memory)
    manager_memory = SessionMemoryConfig()

    rail = ContextProcessorRail(preset=False)
    rail._all_processors = [("SessionMemoryCompressor", compressor_cfg)]
    rail._default_model_binding = (default_model, default_client)
    rail._session_memory_mgr = SessionMemoryManager(manager_memory)
    rail._session_memory_mgr.bind_model_defaults(default_model, default_client)

    assert compressor_cfg.memory is not rail._session_memory_mgr.config

    first_model, first_client = _model_pair("dsv41")
    rail._agent = SimpleNamespace(
        react_agent=SimpleNamespace(_config=SimpleNamespace(model_config_obj=first_model,
                                                            model_client_config=first_client))
    )
    rail._sync_session_memory_model()
    assert compressor_cfg.memory.model is first_model
    assert compressor_cfg.memory.model_client is first_client

    second_model, second_client = _model_pair("glm5.3")
    rail._agent = SimpleNamespace(
        react_agent=SimpleNamespace(_config=SimpleNamespace(model_config_obj=second_model,
                                                            model_client_config=second_client))
    )
    rail._sync_session_memory_model()
    assert compressor_cfg.memory.model is second_model
    assert compressor_cfg.memory.model_client is second_client


def test_context_processor_rail_keeps_explicit_memory_model_with_live_manager():
    """Explicit ``memory.model`` survives the switch on the real production path.

    The manager shares one config object with the processor config, so the
    first ``after_model_call`` used to overwrite an explicitly configured
    ``memory.model`` with the session model before ``_rebind_processor_configs``
    guards could see the original binding. Setting ``_session_memory_mgr``
    exercises that path; the guard-only tests never created a manager.
    """
    from openjiuwen.core.context_engine.processor.forked.compressor.session_memory_compressor import (
        SessionMemoryCompressorConfig,
    )
    from openjiuwen.harness.rails.context_engineer.context_processor_rail import ContextProcessorRail

    default_model, default_client = _model_pair("glm-52")
    explicit_model, explicit_client = _model_pair("cheap-memory-model")
    memory = SessionMemoryConfig()
    memory.model, memory.model_client = explicit_model, explicit_client
    compressor_cfg = SessionMemoryCompressorConfig(enabled=True, memory=memory)

    rail = ContextProcessorRail(preset=False)
    rail._all_processors = [("SessionMemoryCompressor", compressor_cfg)]
    rail._default_model_binding = (default_model, default_client)
    rail._session_memory_mgr = SessionMemoryManager(memory)
    rail._session_memory_mgr.bind_model_defaults(default_model, default_client)
    rail._agent = SimpleNamespace(
        react_agent=SimpleNamespace(_config=SimpleNamespace(model_config_obj=_model_pair("dsv41")[0],
                                                            model_client_config=_model_pair("dsv41")[1]))
    )

    rail._sync_session_memory_model()

    assert memory.model is explicit_model
    assert memory.model_client is explicit_client
    assert rail._session_memory_mgr.config.model is explicit_model
    assert rail._session_memory_mgr.config.model_client is explicit_client


def test_session_memory_update_agent_follows_default_but_keeps_explicit_model():
    """An unset binding follows the session; an explicit one never moves."""
    from openjiuwen.core.context_engine.context.session_memory_manager import SessionMemoryUpdateAgent

    # Default-filled binding follows the switch.
    following = SessionMemoryUpdateAgent(SessionMemoryConfig())
    following.bind_model_defaults(*_model_pair("glm-52"))
    following.rebind_model(*_model_pair("dsv41"))
    assert following._config.model.model_name == "dsv41"
    assert following._config.model_client.model_name == "dsv41"

    # Explicit binding stays, and caches are not invalidated by the no-op.
    # A user-set binding is present before the agent is constructed, which is
    # how production configures ``SessionMemoryCompressorConfig.memory``.
    explicit_model, explicit_client = _model_pair("cheap-memory-model")
    explicit_cfg = SessionMemoryConfig()
    explicit_cfg.model, explicit_cfg.model_client = explicit_model, explicit_client
    pinned = SessionMemoryUpdateAgent(explicit_cfg)
    pinned.bind_model_defaults(explicit_model, explicit_client)
    cached_agent = object()
    pinned._agent = cached_agent
    pinned.rebind_model(*_model_pair("dsv41"))
    assert pinned._config.model is explicit_model
    assert pinned._config.model_client is explicit_client
    assert pinned._agent is cached_agent
