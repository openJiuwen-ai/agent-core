# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""504 belongs to its own fast-fail kind, not to the transient retry family."""

from openjiuwen.core.context_engine.processor.forked.compressor.base import (
    _TRANSIENT_COMPRESSION_ERROR_KINDS,
)
from openjiuwen.core.context_engine.processor.forked.compressor.support.compression_executor import (
    CompressionErrorKind,
    _extract_status_code,
    classify_compression_error,
)


def _status_error(status_code: int | None = None, **extra) -> Exception:
    error = RuntimeError("upstream failed")
    if status_code is not None:
        error.status_code = status_code  # type: ignore[attr-defined]
    for key, value in extra.items():
        setattr(error, key, value)
    return error


def test_status_504_is_gateway_timeout():
    assert (
        classify_compression_error(_status_error(504)).kind
        is CompressionErrorKind.GATEWAY_TIMEOUT
    )


def test_gateway_timeout_text_is_gateway_timeout():
    error = RuntimeError("Error code: 504 - Gateway Timeout")

    assert classify_compression_error(error).kind is CompressionErrorKind.GATEWAY_TIMEOUT


def test_504_in_aggregated_failures_is_gateway_timeout():
    """Routing errors carry the code under details.failures, not at top level."""
    error = _status_error(
        details={
            "failures": [
                {"provider": "a", "status_code": 502},
                {"provider": "b", "status_code": 504},
            ]
        }
    )

    # Assert on the code path, not the text fallback: str(details) also carries
    # "504", so only a direct probe proves the failures branch itself wins.
    assert _extract_status_code(error) == 504
    assert classify_compression_error(error).kind is CompressionErrorKind.GATEWAY_TIMEOUT


def test_failures_prefers_504_over_earlier_502():
    """A mixed router report must not be downgraded to the transient 502 branch."""
    error = _status_error(
        details={
            "failures": [
                {"provider": "a", "status_code": 502},
                {"provider": "b", "status_code": 504},
            ]
        }
    )

    assert _extract_status_code(error) == 504


def test_failures_without_504_keeps_first_code():
    error = _status_error(details={"failures": [{"status_code": 502}, {"status_code": 503}]})

    assert _extract_status_code(error) == 502


def test_status_code_in_details_is_honoured():
    error = _status_error(details={"status_code": 504})

    assert classify_compression_error(error).kind is CompressionErrorKind.GATEWAY_TIMEOUT


def test_server_unstable_codes_stay_transient():
    for status_code in (500, 502, 503):
        error = _status_error(status_code)
        assert classify_compression_error(error).kind is CompressionErrorKind.SERVER_UNSTABLE


def test_gateway_timeout_is_not_retried():
    """The whole point of the split: 504 must not enter the transient retry set."""
    assert CompressionErrorKind.GATEWAY_TIMEOUT not in _TRANSIENT_COMPRESSION_ERROR_KINDS
