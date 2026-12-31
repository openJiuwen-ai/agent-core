# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Tests for unknown charset fallback in BaseResponseParser._decode_bytes."""

import pytest

from openjiuwen.core.foundation.tool.service_api.response_parser import ParserRegistry


def test_unknown_charset_falls_back_to_utf8():
    registry = ParserRegistry()
    payload = b'{"title": "ok", "msg": "\xe4\xb8\xad\xe6\x96\x87"}'
    assert registry.parse({"Content-Type": "application/json; charset=utf8mb4"}, payload, 200) == {
        "title": "ok",
        "msg": "中文",
    }
    assert registry.parse({"Content-Type": "text/plain; charset=unknown-xyz"}, b"hello", 200) == "hello"


def test_known_charset_decode_failure_is_not_masked():
    """A known codec with invalid bytes must keep raising, not decode as replacement chars."""
    registry = ParserRegistry()
    data = "中文测试".encode("gbk") + b"\xff"
    with pytest.raises(ValueError) as exc:
        registry.parse({"Content-Type": "text/plain; charset=gbk"}, data, 200)
    assert isinstance(exc.value.__cause__, UnicodeDecodeError)
