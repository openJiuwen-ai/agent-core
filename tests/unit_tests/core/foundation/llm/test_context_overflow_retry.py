# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""A prompt longer than the window is a hard 400: trim once instead of retrying."""

from __future__ import annotations

import pytest

from openjiuwen.core.foundation.llm.model_clients import context_overflow
from openjiuwen.core.foundation.llm.model_clients.openai_model_client import OpenAIModelClient

OVERFLOW_MESSAGE = (
    "Error code: 400 - This model's maximum context length is 200000 tokens. "
    "However, you requested 1 output tokens and your prompt contains at least "
    "200000 input tokens, for a total of at least 200001 tokens."
)


def _overflow_error(message: str = OVERFLOW_MESSAGE) -> Exception:
    return RuntimeError(message)


def _messages(count: int, chars_per_message: int = 3000) -> list[dict]:
    body = "x" * chars_per_message
    return [{"role": "system", "content": "instructions"}] + [
        {"role": "user", "content": f"round-{index}:{body}"} for index in range(count)
    ]


class _StubCompletions:
    async def create(self, **kwargs):
        return {"ok": True}


class _StubClient:
    """Minimal stand-in for AsyncOpenAI: the helper only touches .chat."""

    def __init__(self) -> None:
        self.chat = type("_Chat", (), {"completions": _StubCompletions()})()


class _FakeFallback:
    """Stands in for the retry/fallback transport around the SDK call."""

    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.calls: list[dict] = []
        # Snapshot the length: the caller mutates params["messages"] in place.
        self.message_counts: list[int] = []

    async def call(self, fn, params, *, is_stream=False):
        self.calls.append(params)
        self.message_counts.append(len(params.get("messages") or []))
        if len(self.calls) <= self.failures:
            raise _overflow_error()
        return {"ok": True, "messages": params.get("messages")}


def _client(failures: int) -> tuple[OpenAIModelClient, _FakeFallback]:
    client = object.__new__(OpenAIModelClient)
    fallback = _FakeFallback(failures)
    client._chat_request_fallback = fallback
    return client, fallback


def test_overflow_marker_recognised() -> None:
    assert context_overflow.is_context_overflow(_overflow_error()) is True
    assert context_overflow.is_context_overflow(RuntimeError("connection reset")) is False


def test_limit_parsed_out_of_the_error() -> None:
    assert context_overflow.parse_context_limit(_overflow_error()) == 200000
    assert context_overflow.parse_context_limit(
        _overflow_error("context_length_exceeded: maximum context length is 128000 tokens")
    ) == 128000
    assert context_overflow.parse_context_limit(RuntimeError("boom")) is None


def test_trim_keeps_system_and_newest_messages() -> None:
    messages = _messages(20)
    # ~1000 estimated tokens per message: a 5000-token window leaves room for a
    # couple of rounds plus the system prompt.
    trimmed = context_overflow.trim_messages_for_limit(messages, 5000)

    assert trimmed is not None
    assert trimmed[0]["role"] == "system"
    assert trimmed[-1] == messages[-1]
    assert len(trimmed) < len(messages)


def test_trim_declines_when_nothing_can_be_dropped() -> None:
    assert context_overflow.trim_messages_for_limit(_messages(20), 0) is None
    assert context_overflow.trim_messages_for_limit([{"role": "system", "content": "x"}], 10) is None
    # Already inside the budget: no retry needed.
    assert context_overflow.trim_messages_for_limit(_messages(2), 200000) is None


def _tool_rounds(pairs: int, chars_per_message: int = 3000) -> list[dict]:
    """Rounds shaped like a tool-using agent: user, assistant(tool_calls), tool."""
    body = "x" * chars_per_message
    messages: list[dict] = [{"role": "system", "content": "instructions"}]
    for index in range(pairs):
        messages.append({"role": "user", "content": f"task-{index}:{body}"})
        messages.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": f"call-{index}", "type": "function",
                                "function": {"name": "f", "arguments": "{}"}}],
            }
        )
        messages.append({"role": "tool", "tool_call_id": f"call-{index}", "content": body})
    return messages


def test_trim_never_starts_the_tail_on_an_orphaned_tool_result() -> None:
    messages = _tool_rounds(10)
    # Every tail size that lands mid-group must be shifted to a legal boundary.
    for limit in (4000, 6000, 9000, 15000):
        trimmed = context_overflow.trim_messages_for_limit(messages, limit)
        if trimmed is None:
            continue
        assert trimmed[0]["role"] == "system"
        first_round = trimmed[1]
        assert first_round["role"] != "tool", f"tail starts on an orphaned tool result at limit={limit}"
        # A tool message still in the tail must follow its own assistant call.
        for position, message in enumerate(trimmed):
            if message["role"] == "tool":
                previous = trimmed[position - 1]
                assert previous["role"] in ("assistant", "tool")
                if previous["role"] == "assistant":
                    assert previous["tool_calls"][0]["id"] == message["tool_call_id"]


@pytest.mark.asyncio
async def test_overflow_retries_once_with_trimmed_prompt() -> None:
    client, fallback = _client(failures=1)
    params = {"model": "m", "messages": _messages(20)}

    result = await client._call_with_context_trim(_StubClient(), params, is_stream=False)

    assert result["ok"] is True
    assert len(fallback.calls) == 2, "one retry, not a loop"
    assert fallback.message_counts[1] < fallback.message_counts[0]
    assert fallback.calls[1]["messages"][-1] == params["messages"][-1]


@pytest.mark.asyncio
async def test_non_overflow_error_is_not_retried() -> None:
    client = object.__new__(OpenAIModelClient)
    fallback = _FakeFallback(failures=1)
    fallback.call = _raise_connection_error  # type: ignore[method-assign]
    client._chat_request_fallback = fallback

    with pytest.raises(RuntimeError, match="connection reset"):
        await client._call_with_context_trim(
            _StubClient(), {"messages": _messages(4)}, is_stream=False
        )


async def _raise_connection_error(fn, params, *, is_stream=False):
    raise RuntimeError("connection reset")


@pytest.mark.asyncio
async def test_second_overflow_surfaces_instead_of_looping() -> None:
    client, fallback = _client(failures=2)
    params = {"model": "m", "messages": _messages(20)}

    with pytest.raises(RuntimeError, match="maximum context length"):
        await client._call_with_context_trim(_StubClient(), params, is_stream=False)
    assert len(fallback.calls) == 2
