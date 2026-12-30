#!/usr/bin/env python
# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Regression tests for GitCode #2800: HTTP header lookup must be case-insensitive."""

import pytest

from openjiuwen.core.foundation.tool.service_api.response_parser import ParserRegistry


@pytest.mark.parametrize("header_case", ["Content-Type", "content-type", "CONTENT-TYPE", "CoNtEnT-tYpE"])
def test_json_parser_respects_charset_regardless_of_header_case(header_case):
    """Lowercase content-type with non-UTF-8 charset must decode correctly."""
    registry = ParserRegistry()
    data = '{"city": "北京"}'.encode("gbk")
    result = registry.parse({header_case: "application/json; charset=gbk"}, data, 200)
    assert result == {"city": "北京"}


@pytest.mark.parametrize("header_case", ["Content-Type", "content-type", "cOnTeNt-TyPe"])
def test_text_parser_respects_charset_regardless_of_header_case(header_case):
    """Lowercase content-type with non-UTF-8 charset must decode correctly."""
    registry = ParserRegistry()
    data = "你好".encode("gbk")
    result = registry.parse({header_case: "text/plain; charset=gbk"}, data, 200)
    assert result == "你好"


@pytest.mark.parametrize("accept_case", ["Accept", "accept", "ACCEPT"])
def test_json_parser_uses_accept_fallback_regardless_of_case(accept_case):
    """Without Content-Type, lowercase Accept header must still select JSON parser."""
    registry = ParserRegistry()
    result = registry.parse({accept_case: "application/json"}, b'{"ok": true}', 200)
    assert result == {"ok": True}


@pytest.mark.parametrize("accept_case", ["Accept", "accept", "aCcEpT"])
def test_text_parser_uses_accept_fallback_regardless_of_case(accept_case):
    """Without Content-Type, lowercase Accept header must still select text parser."""
    registry = ParserRegistry()
    result = registry.parse({accept_case: "text/plain"}, b"hello", 200)
    assert result == "hello"


def test_get_header_ignores_none_values():
    """A None header value must not mask a valid case-insensitive match."""
    registry = ParserRegistry()
    result = registry.parse({"Content-Type": None, "content-type": "application/json; charset=gbk"},
                            '{"city": "北京"}'.encode("gbk"), 200)
    assert result == {"city": "北京"}
