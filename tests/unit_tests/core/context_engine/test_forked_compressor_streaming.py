# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""Focused coverage for the streaming branch of the forked prefix compressors.

``DialogueCompressor`` / ``CurrentRoundCompressor`` / ``RoundLevelCompressor``
all inherit ``PrefixCompactProcessor`` and share one ``CompressionExecutor``,
so one streaming implementation covers all three.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from openjiuwen.core.context_engine.processor.forked.compressor.dialogue_compressor import (
    DialogueCompressor,
    DialogueCompressorConfig,
)
from openjiuwen.core.context_engine.processor.forked.compressor.support.compression_executor import (
    CompressionExecutor,
    CompressionRequest,
)
from openjiuwen.core.foundation.llm import (
    AssistantMessage,
    ModelClientConfig,
    ModelRequestConfig,
    UserMessage,
)
from openjiuwen.core.foundation.llm.schema.message import UsageMetadata
from openjiuwen.core.foundation.llm.schema.message_chunk import AssistantMessageChunk


SNAPSHOT = "<state_snapshot>summary</state_snapshot>"


def _model_config() -> ModelRequestConfig:
    return ModelRequestConfig(model="test-model")


def _client_config() -> ModelClientConfig:
    return ModelClientConfig(
        client_provider="OpenAI",
        api_key="test-key",
        api_base="http://test.local",
        verify_ssl=False,
    )


def _usage() -> UsageMetadata:
    return UsageMetadata(
        model_name="test-model",
        input_tokens=100,
        output_tokens=20,
        total_tokens=120,
    )


def _request() -> CompressionRequest:
    return CompressionRequest(
        prompt="compress this",
        context_messages=[UserMessage(content="ctx")],
    )


def _compressor(use_streaming: bool, chunks):
    config = DialogueCompressorConfig(
        model=_model_config(),
        model_client=_client_config(),
        use_streaming=use_streaming,
    )
    compressor = DialogueCompressor(config)
    model = MagicMock()

    async def _stream(*args, **kwargs):
        for chunk in chunks:
            yield chunk

    model.stream = MagicMock(side_effect=_stream)
    model.invoke = AsyncMock(
        return_value=AssistantMessage(
            content=SNAPSHOT,
            usage_metadata=_usage(),
            finish_reason="stop",
        )
    )
    compressor._compression_executor = CompressionExecutor(model)
    return compressor


@pytest.mark.asyncio
async def test_streaming_flag_uses_the_stream_api():
    compressor = _compressor(
        True,
        [
            AssistantMessageChunk(content=SNAPSHOT, finish_reason="null"),
            AssistantMessageChunk(content="", usage_metadata=_usage(), finish_reason="stop"),
        ],
    )

    result = await compressor._invoke_compression(context=MagicMock(), request=_request())

    assert result.content == SNAPSHOT
    compressor._compression_executor._model.stream.assert_called_once()
    compressor._compression_executor._model.invoke.assert_not_called()


@pytest.mark.asyncio
async def test_streaming_disabled_keeps_the_invoke_api():
    compressor = _compressor(False, [])

    await compressor._invoke_compression(context=MagicMock(), request=_request())

    compressor._compression_executor._model.invoke.assert_awaited_once()
    compressor._compression_executor._model.stream.assert_not_called()


@pytest.mark.asyncio
async def test_list_content_chunks_are_normalized():
    """``content`` may be a list of parts instead of a plain string."""
    compressor = _compressor(
        True,
        [
            AssistantMessageChunk(content=[{"type": "text", "text": "<state_snapshot>"}], finish_reason="null"),
            AssistantMessageChunk(content=[{"type": "text", "text": "summary"}], finish_reason="null"),
        ],
    )

    result = await compressor._invoke_compression(context=MagicMock(), request=_request())

    assert result.content == "<state_snapshot>summary"


@pytest.mark.asyncio
async def test_compression_logs_the_consumed_tokens(caplog):
    compressor = _compressor(
        True,
        [
            AssistantMessageChunk(content=SNAPSHOT, finish_reason="null"),
            AssistantMessageChunk(content="", usage_metadata=_usage(), finish_reason="stop"),
        ],
    )

    with caplog.at_level(logging.INFO):
        await compressor._invoke_compression(context=MagicMock(), request=_request())

    messages = [r.getMessage() for r in caplog.records if "[CompressionUsage]" in r.getMessage()]
    assert messages, "expected a [CompressionUsage] log line"
    assert "output_tokens=20" in messages[-1]
    assert "input_tokens=100" in messages[-1]
    assert "streaming=True" in messages[-1]
