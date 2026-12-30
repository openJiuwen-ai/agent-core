#!/usr/bin/env python
# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Regression tests for GitCode #2629: CRLF JSON fenced blocks must parse."""

import pytest

from openjiuwen.core.foundation.llm.output_parsers.json_output_parser import JsonOutputParser


@pytest.mark.asyncio
async def test_parse_json_fence_with_crlf():
    text = '```json\r\n{"n": 1}\r\n```'
    assert await JsonOutputParser().parse(text) == {"n": 1}


@pytest.mark.asyncio
async def test_parse_json_fence_lf_and_crlf_agree():
    lf = '```json\n{"n": 1, "items": [1, 2]}\n```'
    crlf = lf.replace("\n", "\r\n")
    parser = JsonOutputParser()
    assert await parser.parse(lf) == await parser.parse(crlf) == {"n": 1, "items": [1, 2]}


@pytest.mark.asyncio
async def test_parse_multiple_crlf_fences():
    text = '```json\r\n{"a": 1}\r\n```\r\n```json\r\n{"b": 2}\r\n```'
    assert await JsonOutputParser().parse(text) == {"a": 1}


@pytest.mark.asyncio
async def test_stream_parse_crlf_fences():
    parser = JsonOutputParser()

    async def chunks():
        for c in ["```json\r", "\n", '{"n": ', "1}\r\n", "```"]:
            yield c

    results = []
    async for item in parser.stream_parse(chunks()):
        results.append(item)
    assert results == [{"n": 1}]
