# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for the unified context-overflow error detector (ContextUtils / ContextEngine / CompressionExecutor)."""

from types import SimpleNamespace

import pytest

from openjiuwen.core.context_engine import ContextEngine
from openjiuwen.core.context_engine.context.context_utils import ContextUtils
from openjiuwen.core.context_engine.processor.compressor.support.compression_executor import (
    CompressionErrorKind,
    classify_compression_error,
)


@pytest.mark.parametrize(
    "exc",
    [
        RuntimeError("This model's maximum context length is 128000 tokens"),
        RuntimeError("error code: context_length_exceeded"),
        RuntimeError("Range of input length should be [1, 131072]"),
        RuntimeError("prompt is too long: 210000 tokens > 200000 maximum"),
        RuntimeError("input is too long for requested model"),
        RuntimeError("Request too large for model"),
        RuntimeError("too many tokens in prompt"),
        RuntimeError("token limit exceeded for request"),
        RuntimeError("Input exceeds the context window of this model"),
        RuntimeError("Exceeds max context size"),
        RuntimeError("Request failed with payload too large"),
    ],
)
def test_unified_overflow_detector_matches_known_overflow_messages(exc: Exception) -> None:
    assert ContextUtils.is_context_overflow_error(exc) is True
    assert ContextEngine.is_context_overflow_error(exc) is True
    classified = classify_compression_error(exc)
    assert classified.kind is CompressionErrorKind.CONTEXT_OVERFLOW
    assert classified.is_context_overflow is True


def test_unified_overflow_detector_matches_http_413_and_nested_causes() -> None:
    status_exc = RuntimeError("upstream error")
    status_exc.status_code = 413
    assert ContextUtils.is_context_overflow_error(status_exc) is True
    assert ContextEngine.is_context_overflow_error(status_exc) is True
    assert classify_compression_error(status_exc).kind is CompressionErrorKind.CONTEXT_OVERFLOW

    resp_exc = RuntimeError("upstream error")
    resp_exc.response = SimpleNamespace(status_code=413)
    assert ContextUtils.is_context_overflow_error(resp_exc) is True
    assert classify_compression_error(resp_exc).kind is CompressionErrorKind.CONTEXT_OVERFLOW

    root = RuntimeError("context_length_exceeded")
    wrapped = RuntimeError("invoke failed")
    wrapped.__cause__ = root
    assert ContextUtils.is_context_overflow_error(wrapped) is True
    assert ContextEngine.is_context_overflow_error(wrapped) is True
    assert classify_compression_error(wrapped).kind is CompressionErrorKind.CONTEXT_OVERFLOW

    detail_exc = RuntimeError("bad request")
    detail_exc.details = {"error": {"message": "Range of input length should be [1, 65536]"}}
    assert ContextUtils.is_context_overflow_error(detail_exc) is True
    assert classify_compression_error(detail_exc).kind is CompressionErrorKind.CONTEXT_OVERFLOW


@pytest.mark.parametrize(
    "exc",
    [
        RuntimeError("network timeout while connecting to upstream"),
        RuntimeError("invalid api key provided"),
        RuntimeError("rate limit exceeded, please retry after 30s"),
        RuntimeError("insufficient_quota: check billing details"),
        RuntimeError("output token limit reached"),
        RuntimeError("max_tokens must be <= 4096"),
        RuntimeError("permission denied for requested model"),
        ValueError("malformed JSON body"),
    ],
)
def test_unified_overflow_detector_rejects_non_overflow_errors(exc: Exception) -> None:
    assert ContextUtils.is_context_overflow_error(exc) is False
    assert ContextEngine.is_context_overflow_error(exc) is False
    classified = classify_compression_error(exc)
    assert classified.kind is not CompressionErrorKind.CONTEXT_OVERFLOW
    assert classified.is_context_overflow is False


def test_unified_overflow_detector_rejects_non_413_http_errors_without_overflow_phrase() -> None:
    for code in (400, 401, 403, 429, 500, 503):
        exc = RuntimeError(f"HTTP {code} error")
        exc.status_code = code
        assert ContextUtils.is_context_overflow_error(exc) is False
        assert ContextEngine.is_context_overflow_error(exc) is False
        assert classify_compression_error(exc).is_context_overflow is False
