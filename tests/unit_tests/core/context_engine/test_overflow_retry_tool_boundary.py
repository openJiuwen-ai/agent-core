# coding: utf-8

from __future__ import annotations

from types import SimpleNamespace

import pytest

from openjiuwen.core.context_engine.processor.forked.compressor.base import (
    PrefixCompactProcessor,
    PrefixCompactSpan,
)
from openjiuwen.core.foundation.llm import AssistantMessage, ToolCall, ToolMessage, UserMessage


def _turn(i: int, results: int = 1) -> list:
    calls = [ToolCall(id=f"call_{i}_{k}", type="function", name="bash", arguments="{}") for k in range(results)]
    return [
        UserMessage(content=f"do step {i}"),
        AssistantMessage(content="", tool_calls=calls),
        *[ToolMessage(content="x" * 400, tool_call_id=f"call_{i}_{k}") for k in range(results)],
        AssistantMessage(content=f"step {i} done"),
    ]


def _fake_processor(context_max: int = 400) -> SimpleNamespace:
    # 4 characters count as 1 token, mirroring the reproduction in issue #2703.
    return SimpleNamespace(
        _resolve_context_max=lambda context, kwargs: context_max,
        _count_messages_tokens=lambda messages, context: sum(len(m.content or "") // 4 + 4 for m in messages),
        _count_tools_tokens=lambda tools, context: 0,
    )


def _retry_span(messages: list, budget_ratio: float, protected_tail: list | None = None):
    span = PrefixCompactSpan(
        preserved_prefix=[],
        messages_to_compress=list(messages),
        protected_tail=list(protected_tail or []),
    )
    return PrefixCompactProcessor._build_context_overflow_retry_span(
        _fake_processor(),
        context=None,
        context_window=SimpleNamespace(system_messages=[], tools=[]),
        span=span,
        prompt="summarize",
        budget_ratio=budget_ratio,
    )


def _assert_group_intact(retry: PrefixCompactSpan) -> None:
    last = retry.messages_to_compress[-1]
    assert not (isinstance(last, AssistantMessage) and last.tool_calls)
    assert not isinstance(retry.protected_tail[0], ToolMessage)
    # Every tool result kept in the compressed part still has its assistant call before it.
    called: set[str] = set()
    for message in retry.messages_to_compress:
        if isinstance(message, AssistantMessage):
            called |= {call.id for call in message.tool_calls or []}
        if isinstance(message, ToolMessage):
            assert message.tool_call_id in called


@pytest.mark.parametrize("results", [1, 3])
@pytest.mark.parametrize("budget_ratio", [0.85, 0.65, 0.5])
def test_overflow_retry_span_does_not_split_tool_call_group(results: int, budget_ratio: float):
    retry = _retry_span(_turn(1, results) + _turn(2, results) + _turn(3, results), budget_ratio)

    assert retry is not None
    _assert_group_intact(retry)
    # The moved messages stay in order in front of the original protected tail.
    assert retry.messages_to_compress + retry.protected_tail == _turn(1, results) + _turn(2, results) + _turn(
        3, results
    )


def test_overflow_retry_span_keeps_existing_protected_tail():
    tail = [UserMessage(content="latest request")]
    retry = _retry_span(_turn(1) + _turn(2) + _turn(3), 0.85, protected_tail=tail)

    assert retry is not None
    _assert_group_intact(retry)
    assert retry.protected_tail[-1] is tail[0]


def test_overflow_retry_span_without_tool_calls_is_unchanged():
    messages = [UserMessage(content="m" * 200) for _ in range(6)]
    retry = _retry_span(messages, 0.5)

    assert retry is not None
    assert retry.messages_to_compress
    assert retry.messages_to_compress + retry.protected_tail == messages
    assert len(retry.messages_to_compress) < len(messages)


def test_overflow_retry_span_returns_none_when_only_split_inside_first_group():
    # The first message is the assistant tool call; any smaller cut would leave the
    # retry without a complete group, so no retry span should be produced.
    messages = _turn(1)[1:] + _turn(2)[1:]
    span = PrefixCompactSpan(preserved_prefix=[], messages_to_compress=messages, protected_tail=[])
    retry = PrefixCompactProcessor._build_context_overflow_retry_span(
        _fake_processor(context_max=40),
        context=None,
        context_window=SimpleNamespace(system_messages=[], tools=[]),
        span=span,
        prompt="summarize",
        budget_ratio=0.5,
    )

    assert retry is None
