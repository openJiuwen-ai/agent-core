# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Forked FullCompactProcessor: summary text is sanitized, window counting is not.

A tool result carrying a large ``data:image`` payload inside the retained tail
is sent to the model verbatim, so the retained-tail acceptance check must see
its true size and step down to a smaller retention, while the summarization
prompt and the fallback summary must never embed the raw payload.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from openjiuwen.core.context_engine.processor.forked.compressor import full_compact_processor as forked_module
from openjiuwen.core.context_engine.processor.forked.compressor.full_compact_processor import (
    FullCompactProcessor,
    FullCompactProcessorConfig,
)
from openjiuwen.core.context_engine.token.string_length_counter import StringLengthCounter
from openjiuwen.core.foundation.llm import (
    AssistantMessage,
    ToolCall,
    ToolMessage,
    UserMessage,
)

_PAYLOAD = "QUJD" * 60_000
_DATA_URL = "data:image/png;base64," + _PAYLOAD
_THRESHOLD = 20_000


def _active_messages() -> list:
    messages: list = [UserMessage(content="inspect the screenshots")]
    for index in range(5):
        call_id = f"call_{index}"
        messages.append(
            AssistantMessage(
                content="",
                tool_calls=[ToolCall(id=call_id, type="function", name="capture", arguments="{}")],
            )
        )
        content = f"result: {_DATA_URL}" if index == 4 else f"result {index}"
        messages.append(ToolMessage(content=content, tool_call_id=call_id))
    messages.append(UserMessage(content="what next?"))
    return messages


def _context(counter: StringLengthCounter) -> MagicMock:
    context = MagicMock()
    context.token_counter.return_value = counter
    return context


def _processor() -> FullCompactProcessor:
    processor = FullCompactProcessor(
        FullCompactProcessorConfig(
            trigger_total_tokens=_THRESHOLD,
            messages_to_keep=10,
            session_memory_enabled=False,
        )
    )
    processor.build_reinjected_state_messages = MagicMock(return_value=[])  # type: ignore[method-assign]
    return processor


def test_summary_serialization_and_fallback_exclude_raw_base64() -> None:
    processor = _processor()
    messages = _active_messages()

    serialized = processor._serialize_messages(messages)
    fallback = processor._build_fallback_summary(messages)

    assert _PAYLOAD not in serialized
    assert "[image:data-url-omitted]" in serialized
    assert _PAYLOAD not in fallback
    assert "[image:data-url-omitted]" in fallback


@pytest.mark.asyncio
async def test_forced_compact_rejects_oversized_retention_and_steps_down(monkeypatch) -> None:
    processor = _processor()
    processor.set_force_compact(True)
    messages = _active_messages()
    counter = StringLengthCounter()
    context = _context(counter)

    # The payload message really sits in the retained tail of the first attempt.
    kept = processor._select_messages_to_keep(messages, keep_recent=10)
    assert any(isinstance(m, ToolMessage) and _DATA_URL in m.content for m in kept)

    prompts: list = []

    async def _fake_invoke(model, *, messages, tools):
        prompts.append(messages)
        response = MagicMock()
        response.content = "<summary>short summary</summary>"
        return response

    monkeypatch.setattr(forked_module, "_invoke_via_stream", _fake_invoke)
    processor._model = MagicMock()
    processor._record_compression_usage = MagicMock()  # type: ignore[method-assign]

    tokens_by_attempt: list[int] = []
    original_count = processor._count_context_window_tokens

    def _recording_count(*args, **kwargs):
        value = original_count(*args, **kwargs)
        tokens_by_attempt.append(value)
        return value

    processor._count_context_window_tokens = _recording_count  # type: ignore[method-assign]

    result = await processor._try_full_compact_adaptive_chain(
        context=context,
        prefix=[],
        active_messages=messages,
        system_messages=[],
        tools=[],
        threshold=_THRESHOLD,
    )

    # Summary prompt sent to the summarization model carries no raw payload.
    assert prompts
    assert all(_PAYLOAD not in str(message.content) for message in prompts[0])

    # Attempts 0 and 1 (messages_to_keep=10) are rejected on their true size;
    # attempt 2 (messages_to_keep=0) is the first that fits.
    assert len(tokens_by_attempt) == 3
    assert tokens_by_attempt[0] > _THRESHOLD
    assert tokens_by_attempt[1] > _THRESHOLD
    assert tokens_by_attempt[2] <= _THRESHOLD

    assert result is not None
    assert not any(isinstance(m, ToolMessage) for m in result)
    assert counter.count_messages(result) <= _THRESHOLD
