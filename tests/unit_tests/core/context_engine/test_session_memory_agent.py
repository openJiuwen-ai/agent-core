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


def _memory_window(message_count: int, tool_count: int = 0) -> ContextWindow:
    return ContextWindow(
        system_messages=[],
        context_messages=[UserMessage(content=f"m{i}") for i in range(message_count)],
        tools=[ToolInfo(name=f"t{i}", description="d", parameters={}) for i in range(tool_count)],
    )


def test_transient_failure_backs_off_exponentially(monkeypatch: pytest.MonkeyPatch) -> None:
    """A gateway hiccup must not re-send the same big request on every turn."""
    manager = SessionMemoryManager(SessionMemoryConfig())
    window = _memory_window(2)

    # A 504 is the real production case: one blip used to stop updates for 30 min.
    manager._record_failure("s1", RuntimeError("InternalServerError: Error code: 504"))
    state = manager._failure_state["s1"]
    assert state.kind == "server_unstable"
    assert state.permanent is False
    assert state.retry_at - __import__("time").monotonic() > 0
    assert manager._failure_blocks_schedule("s1", window) is True

    # Second consecutive failure doubles the delay instead of retrying at once.
    first_delay = state.retry_at - __import__("time").monotonic()
    manager._record_failure("s1", RuntimeError("Error code: 504"))
    second_delay = manager._failure_state["s1"].retry_at - __import__("time").monotonic()
    assert second_delay > first_delay

    assert manager._failure_state["s1"].attempts == 2


def test_transient_failure_retries_after_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = SessionMemoryManager(SessionMemoryConfig())
    window = _memory_window(2)
    manager._record_failure("s1", TimeoutError("read timeout"))

    clock = [manager._failure_state["s1"].retry_at + 1.0]
    monkeypatch.setattr(
        "openjiuwen.core.context_engine.context.session_memory_manager.time.monotonic",
        lambda: clock[0],
    )

    assert manager._failure_blocks_schedule("s1", window) is False


def test_permanent_failure_waits_for_context_change(monkeypatch: pytest.MonkeyPatch) -> None:
    """A request the endpoint rejects must not be retried until the window changes."""
    manager = SessionMemoryManager(SessionMemoryConfig())
    window = _memory_window(2)
    manager._record_failure(
        "s1",
        RuntimeError("BadRequestError: this model's maximum context length is 200000 tokens"),
    )
    assert manager._failure_state["s1"].permanent is True

    # Time passing does not help, and the first check pins the rejected shape.
    clock = [10**9]
    monkeypatch.setattr(
        "openjiuwen.core.context_engine.context.session_memory_manager.time.monotonic",
        lambda: clock[0],
    )
    assert manager._failure_blocks_schedule("s1", window) is True
    assert manager._failure_blocks_schedule("s1", window) is True

    # A changed context earns exactly one retry.
    assert manager._failure_blocks_schedule("s1", _memory_window(4)) is False


def test_permanent_failure_respects_backoff_on_changed_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Normal turns append messages, so a marker-only gate retries every turn."""
    manager = SessionMemoryManager(SessionMemoryConfig())
    manager._record_failure(
        "s1",
        RuntimeError("BadRequestError: this model's maximum context length is 200000 tokens"),
    )
    retry_at = manager._failure_state["s1"].retry_at

    # The rejected shape is pinned on first look.
    assert manager._failure_blocks_schedule("s1", _memory_window(2)) is True

    # Even though the window grew, the backoff still holds the retry back.
    monkeypatch.setattr(
        "openjiuwen.core.context_engine.context.session_memory_manager.time.monotonic",
        lambda: retry_at - 1.0,
    )
    assert manager._failure_blocks_schedule("s1", _memory_window(3)) is True

    # Once the delay elapses the changed context earns a retry.
    monkeypatch.setattr(
        "openjiuwen.core.context_engine.context.session_memory_manager.time.monotonic",
        lambda: retry_at + 1.0,
    )
    assert manager._failure_blocks_schedule("s1", _memory_window(3)) is False


def test_success_clears_failure_state() -> None:
    manager = SessionMemoryManager(SessionMemoryConfig())
    manager._record_failure("s1", RuntimeError("Error code: 503"))
    assert "s1" in manager._failure_state

    class _DoneTask:
        def cancelled(self) -> bool:
            return False

        def exception(self):
            return None

    manager._on_task_done("s1", _DoneTask())  # type: ignore[arg-type]
    assert "s1" not in manager._failure_state


def test_task_failure_records_backoff_state() -> None:
    manager = SessionMemoryManager(SessionMemoryConfig())

    class _FailedTask:
        def cancelled(self) -> bool:
            return False

        def exception(self):
            return RuntimeError("Error code: 504")

    manager._on_task_done("s1", _FailedTask())  # type: ignore[arg-type]
    assert manager._failure_state["s1"].attempts == 1
    assert manager._failure_state["s1"].kind == "server_unstable"


def test_shutdown_clears_failure_state() -> None:
    """The manager outlives sessions; shutdown must not leak per-session state."""
    manager = SessionMemoryManager(SessionMemoryConfig())
    manager._record_failure("s1", RuntimeError("Error code: 504"))
    manager._record_failure("s2", RuntimeError("Error code: 503"))
    assert set(manager._failure_state) == {"s1", "s2"}

    manager.shutdown()

    assert manager._failure_state == {}


def _fake_update_ctx(session_id: str = "s1") -> SimpleNamespace:
    state: dict = {}
    session = SimpleNamespace(
        get_session_id=lambda: session_id,
        get_state=lambda key: state.get(key),
        update_state=lambda payload: state.update(payload),
    )
    context = SimpleNamespace(get_messages=lambda: [])
    return SimpleNamespace(
        session=session,
        context=context,
        inputs=SimpleNamespace(messages=[], tools=[]),
        _state=state,
    )


@pytest.mark.asyncio
async def test_maybe_schedule_update_skips_while_backoff_active(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Wiring: an active backoff must stop the update before any side effect."""
    manager = SessionMemoryManager(SessionMemoryConfig())
    ctx = _fake_update_ctx()
    workspace = SimpleNamespace(root_path=str(tmp_path))

    manager._record_failure("s1", RuntimeError("InternalServerError: Error code: 504"))

    scheduled: list[int] = []
    monkeypatch.setattr(
        "openjiuwen.core.context_engine.context.session_memory_manager."
        "SessionMemoryManager.should_update",
        lambda *args, **kwargs: scheduled.append(1) or True,
    )

    await manager.maybe_schedule_update(ctx, workspace=workspace)

    # Gated out before scheduling: no task, and no runtime written for the session.
    assert manager._tasks == {}
    assert "s1" not in manager._tasks
    assert scheduled == []
    assert "__session_memory__" not in ctx._state


@pytest.mark.asyncio
async def test_maybe_schedule_update_proceeds_after_backoff(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once the delay elapses the gate opens and the runtime is prepared again."""
    manager = SessionMemoryManager(SessionMemoryConfig())
    ctx = _fake_update_ctx()
    workspace = SimpleNamespace(root_path=str(tmp_path))

    manager._record_failure("s1", RuntimeError("Error code: 504"))
    retry_at = manager._failure_state["s1"].retry_at
    monkeypatch.setattr(
        "openjiuwen.core.context_engine.context.session_memory_manager.time.monotonic",
        lambda: retry_at + 1.0,
    )

    scheduled: list[int] = []
    monkeypatch.setattr(
        "openjiuwen.core.context_engine.context.session_memory_manager."
        "SessionMemoryManager.should_update",
        lambda *args, **kwargs: scheduled.append(1) or False,
    )

    await manager.maybe_schedule_update(ctx, workspace=workspace)

    # Past the gate: should_update is consulted and the runtime carries the notes path.
    assert scheduled == [1]
    runtime = ctx._state["__session_memory__"]
    assert runtime["memory_path"].endswith("session_context.md")
    assert runtime["session_id"] == "s1"
    assert manager._tasks == {}
