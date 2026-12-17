# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for case-insensitive HTTP header matching in response parsers."""

import pytest

from openjiuwen.core.foundation.tool.service_api.response_parser import (
    JsonResponseParser,
    ParserRegistry,
    TextResponseParser,
)

_HTTP_OK = 200


class TestResponseParserCaseInsensitiveHeaders:
    """Verify Content-Type and Accept header lookups ignore header-name casing."""

    @staticmethod
    @pytest.mark.parametrize("header_name", ["content-type", "CONTENT-TYPE", "Content-type"])
    def test_json_parser_decodes_non_utf8_charset_case_insensitively(header_name: str):
        """JsonResponseParser and ParserRegistry honor charset regardless of Content-Type casing."""
        payload = '{"msg": "你好"}'.encode("gbk")
        headers = {header_name: "application/json; charset=gbk"}

        direct = JsonResponseParser().parse(payload, **headers)
        assert direct == {"msg": "你好"}

        via_registry = ParserRegistry().parse(headers, payload, _HTTP_OK)
        assert via_registry == {"msg": "你好"}

    @staticmethod
    @pytest.mark.parametrize("header_name", ["content-type", "CONTENT-TYPE", "Content-type"])
    def test_text_parser_decodes_non_utf8_charset_case_insensitively(header_name: str):
        """TextResponseParser and ParserRegistry honor charset regardless of Content-Type casing."""
        payload = "你好，世界".encode("gbk")
        headers = {header_name: "text/plain; charset=gbk"}

        direct = TextResponseParser().parse(payload, **headers)
        assert direct == "你好，世界"

        via_registry = ParserRegistry().parse(headers, payload, _HTTP_OK)
        assert via_registry == "你好，世界"

    @staticmethod
    def test_can_parse_accept_header_case_insensitive_and_none_safe():
        """can_parse matches lowercase/uppercase Accept headers and handles Accept=None safely."""
        json_parser = JsonResponseParser()
        assert json_parser.can_parse("", _HTTP_OK, accept="application/json") is True
        assert json_parser.can_parse("", _HTTP_OK, ACCEPT="application/json") is True
        assert json_parser.can_parse("", _HTTP_OK, Accept=None) is False

        text_parser = TextResponseParser()
        assert text_parser.can_parse("", _HTTP_OK, accept="text/plain") is True
        assert text_parser.can_parse("", _HTTP_OK, ACCEPT="text/html") is True
        assert text_parser.can_parse("", _HTTP_OK, Accept=None) is False


    @staticmethod
    @pytest.mark.parametrize("media_type,payload,expected", [
        ("text/plain", "café", "café"),
        ("application/json", '{"msg": "café"}', {"msg": "café"}),
    ])
    def test_unrecognized_charset_uses_utf8(media_type, payload, expected):
        headers = {"content-type": f"{media_type}; charset=unknown-test-codec"}
        assert ParserRegistry().parse(headers, payload.encode("utf-8"), _HTTP_OK) == expected
