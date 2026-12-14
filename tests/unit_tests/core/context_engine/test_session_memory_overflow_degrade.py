# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Degrade session-memory updates when the prompt overflows the model context."""

from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from openjiuwen.core.context_engine import ContextEngine
from openjiuwen.core.context_engine.context.session_memory_manager import (
    SessionMemoryConfig,
    SessionMemoryUpdateAgent,
)
from openjiuwen.core.context_engine.processor.forked.compressor.support.compression_executor import (
    CompressionError,
    CompressionErrorKind,
)
from openjiuwen.core.foundation.llm import (
    AssistantMessage,
    ModelClientConfig,
    ModelRequestConfig,
    SystemMessage,
    UserMessage,
)

OVERFLOW_TEXT = (
    "Error code: 400 - This model's maximum context length is 200000 tokens. "
    "However, you requested 1 output tokens and your prompt contains at least 200000 tokens"
)


def _make_agent(model_name: str = "glm-52") -> SessionMemoryUpdateAgent:
    return SessionMemoryUpdateAgent(
        SessionMemoryConfig(
            model=ModelRequestConfig(model_name=model_name),
            model_client=ModelClientConfig(
                client_provider="OpenAI",
                api_key="test-key",
                api_base="http://test.local",
            ),
        )
    )


def _overflow_error() -> CompressionError:
    return CompressionError(
        kind=CompressionErrorKind.CONTEXT_OVERFLOW,
        message=OVERFLOW_TEXT,
        original_error=RuntimeError(OVERFLOW_TEXT),
    )


def _rounds(count: int, chars_per_message: int = 90000) -> list:
    messages = []
    for index in range(count):
        messages.append(UserMessage(content=f"user-{index}-" + "x" * chars_per_message))
        messages.append(AssistantMessage(content=f"assistant-{index}-" + "y" * chars_per_message))
    return messages


NOTES_PATH = Path("/tmp/notes.md")


def _install_mock_agent(agent: SessionMemoryUpdateAgent, invoke_mock) -> None:
    """Inject an invoke mock without letting _ensure_agent replace it."""
    agent._agent = MagicMock()
    agent._agent.invoke = invoke_mock
    agent._workspace_root = str(NOTES_PATH.parent.parent)


@pytest.mark.asyncio
async def test_overflow_retries_once_with_trimmed_context(caplog):
    """A 400 overflow on the first invoke retries once with trimmed context."""
    agent = _make_agent()
    invoke_mock = AsyncMock(side_effect=[_overflow_error(), MagicMock()])
    _install_mock_agent(agent, invoke_mock)

    await agent.invoke(
        full_context_messages=_rounds(5),
        notes_path=NOTES_PATH,
        current_notes="notes",
    )

    assert invoke_mock.await_count == 2
    first_messages = invoke_mock.await_args_list[0].args[0].context_messages
    retry_messages = invoke_mock.await_args_list[1].args[0].context_messages
    assert len(retry_messages) < len(first_messages)


@pytest.mark.asyncio
async def test_overflow_retry_fails_again_returns_without_raise(caplog):
    """When the trimmed retry still overflows, the update is skipped, not raised."""
    agent = _make_agent()
    invoke_mock = AsyncMock(side_effect=[_overflow_error(), _overflow_error()])
    _install_mock_agent(agent, invoke_mock)

    with caplog.at_level(logging.WARNING, logger="openjiuwen.core.common.logging"):
        await agent.invoke(
            full_context_messages=_rounds(5),
            notes_path=NOTES_PATH,
            current_notes="notes",
        )

    assert invoke_mock.await_count == 2
    assert any("update skipped due to context overflow" in record.message for record in caplog.records)


@pytest.mark.asyncio
async def test_oversized_prompt_message_skips_without_retry(caplog):
    """An oversized memory prompt (test-case replica) cannot be trimmed: skip.

    Mirrors the production incident: the session-memory prompt embeds the
    full notes file (400k+ chars) and alone exceeds the model context, so
    trimming context messages cannot help. The update must be skipped on the
    first overflow without a second model call.
    """
    agent = _make_agent()
    invoke_mock = AsyncMock(side_effect=_overflow_error())
    _install_mock_agent(agent, invoke_mock)
    huge_notes = "n" * 402000

    with caplog.at_level(logging.WARNING, logger="openjiuwen.core.common.logging"):
        await agent.invoke(
            full_context_messages=_rounds(1, chars_per_message=3000),
            notes_path=NOTES_PATH,
            current_notes=huge_notes,
        )

    assert invoke_mock.await_count == 1
    assert any("update skipped due to context overflow" in record.message for record in caplog.records)


@pytest.mark.asyncio
async def test_non_overflow_exception_still_raises():
    """Any other failure keeps the original raise semantics."""
    agent = _make_agent()
    _install_mock_agent(agent, AsyncMock(side_effect=RuntimeError("connection refused")))

    with pytest.raises(RuntimeError, match="connection refused"):
        await agent.invoke(
            full_context_messages=_rounds(1),
            notes_path=NOTES_PATH,
            current_notes="notes",
        )


@pytest.mark.asyncio
async def test_precheck_trims_context_before_first_invoke():
    """An oversized pre-check budget trims context before any model call."""
    agent = _make_agent()
    invoke_mock = AsyncMock(return_value=MagicMock())
    _install_mock_agent(agent, invoke_mock)

    await agent.invoke(
        full_context_messages=_rounds(5),
        notes_path=NOTES_PATH,
        current_notes="notes",
    )

    assert invoke_mock.await_count == 1
    sent_messages = invoke_mock.await_args_list[0].args[0].context_messages
    assert len(sent_messages) < 10


def test_is_context_overflow_exception_matches_provider_text():
    agent = _make_agent()
    assert agent._is_context_overflow_exception(_overflow_error()) is True
    assert agent._is_context_overflow_exception(RuntimeError(OVERFLOW_TEXT)) is True
    assert agent._is_context_overflow_exception(RuntimeError("connection refused")) is False


def test_trim_keeps_most_recent_rounds():
    agent = _make_agent()
    messages = _rounds(5)

    trimmed = agent._trim_context_messages_for_budget(
        context_messages=messages,
        system_messages=[],
        prompt="p" * 3000,
    )

    assert len(trimmed) < len(messages)
    # The most recent round must survive.
    assert trimmed[-1].content.startswith("assistant-4-")


# ---------------------------------------------------------------------------
# ContextEngine.recover_from_model_exception noop circuit-breaker
# ---------------------------------------------------------------------------


def _engine_with_noop_compress(monkeypatch) -> "ContextEngine":

    engine = ContextEngine()

    async def _noop_compress(**_kwargs):
        return "noop"

    monkeypatch.setattr(engine, "compress_context", _noop_compress)
    return engine


def _make_direct_agent(model_name: str = "glm-52") -> SessionMemoryUpdateAgent:
    """Agent in direct_replace mode: the overflow-degrade logic is a parallel path."""
    return SessionMemoryUpdateAgent(
        SessionMemoryConfig(
            model=ModelRequestConfig(model_name=model_name),
            model_client=ModelClientConfig(
                client_provider="OpenAI",
                api_key="test-key",
                api_base="http://test.local",
            ),
            update_mode="direct_replace",
            direct_replace_max_retries=0,
        )
    )


@pytest.mark.asyncio
async def test_direct_replace_overflow_retries_once_with_trimmed_context():
    """direct_replace: a 400 overflow retries once with fewer context messages."""
    agent = _make_direct_agent()
    invoke_mock = AsyncMock(side_effect=[_overflow_error(), MagicMock()])
    agent._invoke_direct_model_with_retry = invoke_mock  # type: ignore[method-assign]

    await agent.invoke(
        full_context_messages=_rounds(5),
        notes_path=NOTES_PATH,
        current_notes="notes",
    )

    assert invoke_mock.await_count == 2
    first_messages = invoke_mock.await_args_list[0].kwargs["prompt_messages"]
    retry_messages = invoke_mock.await_args_list[1].kwargs["prompt_messages"]
    assert len(retry_messages) < len(first_messages)
    # The memory prompt stays last so the model still gets the instruction.
    assert isinstance(retry_messages[-1], UserMessage)


@pytest.mark.asyncio
async def test_direct_replace_retry_fails_again_returns_without_raise(caplog):
    """direct_replace: a second overflow is skipped, never raised."""
    agent = _make_direct_agent()
    invoke_mock = AsyncMock(side_effect=[_overflow_error(), _overflow_error()])
    agent._invoke_direct_model_with_retry = invoke_mock  # type: ignore[method-assign]

    with caplog.at_level(logging.WARNING, logger="openjiuwen.core.common.logging"):
        await agent.invoke(
            full_context_messages=_rounds(5),
            notes_path=NOTES_PATH,
            current_notes="notes",
        )

    assert invoke_mock.await_count == 2
    assert any(
        "update skipped due to context overflow" in record.message
        for record in caplog.records
    )


@pytest.mark.asyncio
async def test_direct_replace_oversized_prompt_skips_without_retry(caplog):
    """direct_replace: a prompt that alone exceeds the budget is sent once, then skipped."""
    agent = _make_direct_agent()
    invoke_mock = AsyncMock(side_effect=_overflow_error())
    agent._invoke_direct_model_with_retry = invoke_mock  # type: ignore[method-assign]

    with caplog.at_level(logging.WARNING, logger="openjiuwen.core.common.logging"):
        await agent.invoke(
            full_context_messages=_rounds(5),
            notes_path=NOTES_PATH,
            current_notes="n" * 402000,
        )

    assert invoke_mock.await_count == 1
    assert any(
        "prompt itself exceeds budget" in record.message for record in caplog.records
    )


@pytest.mark.asyncio
async def test_direct_replace_non_overflow_exception_still_raises():
    """direct_replace: non-overflow failures must propagate, not be swallowed."""
    agent = _make_direct_agent()
    invoke_mock = AsyncMock(side_effect=RuntimeError("boom"))
    agent._invoke_direct_model_with_retry = invoke_mock  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="boom"):
        await agent.invoke(
            full_context_messages=_rounds(5),
            notes_path=NOTES_PATH,
            current_notes="notes",
        )

    assert invoke_mock.await_count == 1


@pytest.mark.asyncio
async def test_direct_replace_precheck_trims_before_first_invoke():
    """direct_replace: budget pre-check trims before the first model call."""
    agent = _make_direct_agent()
    invoke_mock = AsyncMock(side_effect=[MagicMock()])
    agent._invoke_direct_model_with_retry = invoke_mock  # type: ignore[method-assign]

    await agent.invoke(
        full_context_messages=_rounds(5),
        notes_path=NOTES_PATH,
        current_notes="notes",
    )

    assert invoke_mock.await_count == 1
    sent = invoke_mock.await_args_list[0].kwargs["prompt_messages"]
    assert len(sent) < len(_rounds(5))


@pytest.mark.asyncio
async def test_recovery_noop_circuit_breaker(monkeypatch, caplog):
    """After 2 consecutive noops the engine stops attempting recovery."""

    engine = _engine_with_noop_compress(monkeypatch)
    exception = RuntimeError(OVERFLOW_TEXT)

    with caplog.at_level(logging.WARNING):
        assert await engine.recover_from_model_exception(
            context_id="ctx-1", exception=exception
        ) is False
        assert await engine.recover_from_model_exception(
            context_id="ctx-1", exception=exception
        ) is False
        # Third call: circuit breaker trips, compress_context is NOT called.
        assert await engine.recover_from_model_exception(
            context_id="ctx-1", exception=exception
        ) is False

    assert engine._recovery_noop_counts["default_session_id_ctx-1"] == 2
    warnings = [r.message for r in caplog.records if "gave up" in r.message]
    assert warnings, "expected a give-up warning on the third attempt"


@pytest.mark.asyncio
async def test_recovery_noop_breaker_resets_when_context_grows(monkeypatch):
    """A tripped breaker must re-arm once the context changes.

    The forked context id is reused across compaction cycles. If the breaker
    never re-armed, one uncompressible snapshot would disable recovery for the
    rest of the process lifetime.
    """
    engine = _engine_with_noop_compress(monkeypatch)
    counts = [10, 10, 11]
    seen = {"n": 0}

    def _message_count(context_id, session=None):
        value = counts[min(seen["n"], len(counts) - 1)]
        seen["n"] += 1
        return value

    monkeypatch.setattr(engine, "_recovery_message_count", _message_count)
    exception = RuntimeError(OVERFLOW_TEXT)
    key = "default_session_id_ctx-1"

    for _ in range(2):
        assert await engine.recover_from_model_exception(
            context_id="ctx-1", exception=exception
        ) is False
    assert engine._recovery_noop_counts[key] == 2

    # Third call sees a grown context: re-arm and try compressing again.
    assert await engine.recover_from_model_exception(
        context_id="ctx-1", exception=exception
    ) is False
    assert engine._recovery_noop_counts[key] == 1


@pytest.mark.asyncio
async def test_recovery_noop_count_resets_after_success(monkeypatch):

    engine = ContextEngine()
    call_count = {"n": 0}

    async def _compress_once(**_kwargs):
        call_count["n"] += 1
        return "compressed" if call_count["n"] == 1 else "noop"

    monkeypatch.setattr(engine, "compress_context", _compress_once)
    exception = RuntimeError(OVERFLOW_TEXT)

    assert await engine.recover_from_model_exception(context_id="ctx-1", exception=exception) is True
    assert await engine.recover_from_model_exception(context_id="ctx-1", exception=exception) is False
    assert "default_session_id_ctx-1" not in engine._recovery_noop_counts or engine._recovery_noop_counts["default_session_id_ctx-1"] == 1
    # Two consecutive noops still needed to trip after the reset.
    assert await engine.recover_from_model_exception(context_id="ctx-1", exception=exception) is False
    assert await engine.recover_from_model_exception(context_id="ctx-1", exception=exception) is False
    assert engine._recovery_noop_counts["default_session_id_ctx-1"] == 2


@pytest.mark.asyncio
async def test_recovery_noop_logs_token_breakdown(monkeypatch, caplog):
    """The noop log must carry a token estimate and the largest blocks."""

    engine = ContextEngine()
    context = MagicMock()
    context.get_messages.return_value = [
        SystemMessage(content="s" * 3000),
        UserMessage(content="small"),
        UserMessage(content="b" * 300000),
    ]
    monkeypatch.setattr(engine, "get_context", lambda **_kwargs: context)

    async def _noop_compress(**_kwargs):
        return "noop"

    monkeypatch.setattr(engine, "compress_context", _noop_compress)

    with caplog.at_level(logging.WARNING):
        await engine.recover_from_model_exception(
            context_id="ctx-1",
            session=MagicMock(get_session_id=MagicMock(return_value="sess-1")),
            exception=RuntimeError(OVERFLOW_TEXT),
        )

    noop_logs = [r.message for r in caplog.records if "did not change context" in r.message]
    assert noop_logs
    message = noop_logs[0]
    assert "estimated_tokens=" in message
    assert "top_blocks=" in message
    assert "index=2" in message  # the 300k-char block must be named
