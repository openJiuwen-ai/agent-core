from __future__ import annotations

import re
from types import SimpleNamespace
from typing import Any, cast

import pytest

from openjiuwen.core.context_engine import ContextEngine
from openjiuwen.core.context_engine.processor import forked
from openjiuwen.core.context_engine.processor.forked.compressor.round_level_compressor import (
    RoundLevelCompressor,
    RoundLevelCompressorConfig,
)
from openjiuwen.core.foundation.llm import AssistantMessage, BaseMessage, ToolCall, ToolMessage, UserMessage
from openjiuwen.harness.personal_context import agent_support
from tests.unit_tests.harness.personal_context.agent_runtime_helpers import (
    _FakeContext,
)


@pytest.mark.parametrize("tool_count", [1, 2])
def test_round_compressor_never_splits_tool_group_at_compression_boundary(tool_count: int) -> None:
    calls = [ToolCall(id=f"call-{index}", type="function", name="read", arguments="{}") for index in range(tool_count)]
    group: list[BaseMessage] = [
        AssistantMessage(content="", tool_calls=calls),
        *[ToolMessage(content=f"result-{index}", tool_call_id=call.id) for index, call in enumerate(calls)],
    ]
    messages = [UserMessage(content="request"), *group, AssistantMessage(content="recent")]
    compressor = RoundLevelCompressor(RoundLevelCompressorConfig(keep_recent_messages=2))
    span = compressor._build_span(messages)
    assert span.messages_to_compress == messages[:1]
    assert span.protected_tail == [*group, messages[-1]]
    agent_support.validate_personal_context_messages(span.protected_tail)

    compressor = RoundLevelCompressor(RoundLevelCompressorConfig(keep_recent_messages=0))
    span = compressor._build_span(messages)
    assert span.messages_to_compress == messages
    assert span.protected_tail == []


@pytest.mark.asyncio
async def test_native_add_processing_preserves_partial_multi_tool_group_and_repair() -> None:
    from openjiuwen.core.context_engine.processor.forked.compressor.current_round_compressor import (
        CurrentRoundCompressorConfig,
    )
    from openjiuwen.core.context_engine.processor.forked.compressor.dialogue_compressor import DialogueCompressorConfig
    from openjiuwen.core.context_engine.processor.forked.offloader.message_offloader import (
        MessageSummaryOffloaderConfig,
    )
    forked.activate()
    context = await ContextEngine().create_context(processors=[
        ("MessageSummaryOffloader", MessageSummaryOffloaderConfig()),
        ("DialogueCompressor", DialogueCompressorConfig()),
        ("CurrentRoundCompressor", CurrentRoundCompressorConfig(keep_recent_messages=4)),
        ("RoundLevelCompressor", RoundLevelCompressorConfig(keep_recent_messages=0)),
    ], history_messages=[UserMessage(content="request")])
    assistant = AssistantMessage(content="", tool_calls=[
        ToolCall(id="call-1", type="function", name="grep", arguments="{}"),
        ToolCall(id="call-2", type="function", name="write_file", arguments="{}"),
    ])
    await context.add_messages(assistant)
    await context.add_messages(ToolMessage(content="unstructured evidence " * 5_000, tool_call_id="call-1"))
    assert context.get_messages()[1] is assistant
    assert isinstance(context.get_messages()[-1], ToolMessage)
    assert context.get_messages()[-1].tool_call_id == "call-1"
    await context.add_messages(ToolMessage(content="written", tool_call_id="call-2"))
    agent_support.validate_personal_context_messages(context.get_messages())
    await context.add_messages(AssistantMessage(content="invalid final answer"))
    await context.add_messages(UserMessage(content="repair in place"))
    agent_support.validate_personal_context_messages(context.get_messages())
    assert context.get_messages()[1] is assistant


@pytest.mark.asyncio
async def test_iteration_reminder_fires_after_complete_tool_group_at_20_40_60_80_only() -> None:
    pushed: list[str] = []

    class Context:
        def push_steering(self, message: str) -> None:
            pushed.append(message)

    state = {"turn_count": 0}
    for _ in range(100):
        await agent_support._after_react_iteration_reminder(cast(Any, Context()), state=state)

    assert [int(re.search(r"executed (\d+) ReAct", message).group(1)) for message in pushed] == [20, 40, 60, 80]
    assert all(message.startswith("[message from PersonalContext system]\n") for message in pushed)
    assert all("100 ReAct" not in message for message in pushed)

    history: list[object] = [
        AssistantMessage(
            content="",
            tool_calls=[
                ToolCall(id="call-1", type="function", name="read", arguments="{}"),
                ToolCall(id="call-2", type="function", name="grep", arguments="{}"),
            ],
        ),
        ToolMessage(content="one", tool_call_id="call-1"),
        ToolMessage(content="two", tool_call_id="call-2"),
        UserMessage(content=pushed[0]),
    ]
    agent_support.validate_personal_context_messages(history)
    assert isinstance(history[3], UserMessage)


def test_discard_length_tail_keeps_completed_tool_pair() -> None:
    tool_call = ToolCall(id="call-1", type="function", name="write_file", arguments="{}")
    truncated = AssistantMessage(content="partial", finish_reason="length")
    history: list[BaseMessage] = [
        UserMessage(content="build"),
        AssistantMessage(content="", tool_calls=[tool_call]),
        ToolMessage(content="written", tool_call_id="call-1"),
        UserMessage(content="continue"),
        truncated,
    ]
    expected = history[:-1]
    context = _FakeContext(history)
    agent = SimpleNamespace(_get_context_or_error=lambda **_kwargs: context)

    assert agent_support._discard_length_limited_tail(agent, "session", truncated) is True
    assert context.get_messages() == expected
    agent_support.validate_personal_context_messages(context.get_messages())


@pytest.mark.parametrize("finish_reason", ["stop", "tool_calls", "null"])
def test_discard_length_tail_rejects_non_length_result(finish_reason: str) -> None:
    result = AssistantMessage(content="done", finish_reason=finish_reason)
    context = _FakeContext([UserMessage(content="build"), result])
    original = context.get_messages()
    agent = SimpleNamespace(_get_context_or_error=lambda **_kwargs: context)

    assert agent_support._discard_length_limited_tail(agent, "session", result) is False
    assert context.get_messages() == original


def test_discard_length_tail_rejects_non_tail_result() -> None:
    result = AssistantMessage(content="partial", finish_reason="max_tokens")
    context = _FakeContext([UserMessage(content="build"), result, AssistantMessage(content="later")])
    original = context.get_messages()
    agent = SimpleNamespace(_get_context_or_error=lambda **_kwargs: context)

    assert agent_support._discard_length_limited_tail(agent, "session", result) is False
    assert context.get_messages() == original


def test_discard_length_tail_rejects_unclosed_tool_history() -> None:
    tool_call = ToolCall(id="call-1", type="function", name="write_file", arguments="{}")
    result = AssistantMessage(content="partial", finish_reason="length")
    context = _FakeContext(
        [
            UserMessage(content="build"),
            AssistantMessage(content="", tool_calls=[tool_call]),
            result,
        ]
    )
    original = context.get_messages()
    agent = SimpleNamespace(_get_context_or_error=lambda **_kwargs: context)

    assert agent_support._discard_length_limited_tail(agent, "session", result) is False
    assert context.get_messages() == original
