#!/usr/bin/env python
# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Regression tests for GitCode #2841: exact byte cap must not be marked truncated."""

import pytest

from openjiuwen.harness.tools.web._http import _read_capped


class _FakeContent:
    def __init__(self, chunks):
        self._chunks = chunks

    async def iter_chunked(self, n):
        for chunk in self._chunks:
            yield chunk


class _FakeResp:
    def __init__(self, chunks):
        self.content = _FakeContent(chunks)


@pytest.mark.asyncio
@pytest.mark.parametrize("limit,body", [(1, b"x"), (2, b"xy")])
async def test_read_capped_exact_limit_is_not_truncated(limit, body):
    """A complete body whose length equals max_bytes must have truncated=False."""
    result, truncated = await _read_capped(_FakeResp([body]), max_bytes=limit)
    assert (result, truncated) == (body, False)


@pytest.mark.asyncio
async def test_read_capped_exact_total_across_multiple_chunks_is_not_truncated():
    """Exact ceiling reached across chunk boundaries with no trailing data."""
    body, truncated = await _read_capped(_FakeResp([b"aa", b"bbb", b""]), max_bytes=5)
    assert (body, truncated) == (b"aabbb", False)


@pytest.mark.asyncio
async def test_read_capped_over_limit_still_truncated():
    """A body longer than max_bytes must still report truncated=True."""
    body, truncated = await _read_capped(_FakeResp([b"abcdef"]), max_bytes=5)
    assert truncated is True
    assert body == b"abcdef"


@pytest.mark.asyncio
async def test_read_capped_exact_limit_with_trailing_data_is_truncated():
    """Exact ceiling followed by additional bytes must report truncated=True."""
    body, truncated = await _read_capped(_FakeResp([b"ab", b"cde", b"f"]), max_bytes=5)
    assert truncated is True
    assert body == b"abcde"
