#!/usr/bin/env python
# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""Regression tests for GitCode #2799: filter errors must not mask with UnboundLocalError."""

import pytest

from openjiuwen.core.runner.callback import EventFilter, FilterResult
from openjiuwen.core.runner.callback.errors import AbortError
from openjiuwen.core.runner.callback.framework import AsyncCallbackFramework


class _RaisingFilter(EventFilter):
    def __init__(self, exc: Exception):
        super().__init__(name="RaisingFilter")
        self._exc = exc

    async def filter(self, event, callback, *args, **kwargs) -> FilterResult:
        raise self._exc


@pytest.mark.asyncio
async def test_trigger_filter_abort_error_is_not_masked():
    """AbortError raised in a filter must propagate its `cause`, not UnboundLocalError."""
    framework = AsyncCallbackFramework()
    cause = ValueError("filter aborted")
    bad_filter = _RaisingFilter(AbortError("stop", cause=cause))

    @framework.on("evt", filters=[bad_filter])
    async def cb():
        return "never"

    with pytest.raises(ValueError, match="filter aborted"):
        await framework.trigger("evt")


@pytest.mark.asyncio
async def test_trigger_filter_abort_error_without_cause_is_not_masked():
    """AbortError raised in a filter without a cause must propagate itself."""
    framework = AsyncCallbackFramework()
    bad_filter = _RaisingFilter(AbortError("stop"))

    @framework.on("evt", filters=[bad_filter])
    async def cb():
        return "never"

    with pytest.raises(AbortError, match="stop"):
        await framework.trigger("evt")


@pytest.mark.asyncio
async def test_trigger_filter_exception_is_isolated():
    """A regular Exception in a callback filter must be isolated so later callbacks run."""
    framework = AsyncCallbackFramework()
    bad_filter = _RaisingFilter(RuntimeError("boom"))
    executed = []

    @framework.on("evt", filters=[bad_filter])
    async def cb1():
        executed.append("cb1")
        return "ok"

    @framework.on("evt")
    async def cb2():
        executed.append("cb2")
        return "ok2"

    assert await framework.trigger("evt") == ["ok2"]
    assert executed == ["cb2"]


@pytest.mark.asyncio
async def test_trigger_generator_filter_exception_is_isolated():
    """trigger_generator must not raise UnboundLocalError when a filter raises."""
    framework = AsyncCallbackFramework()
    bad_filter = _RaisingFilter(RuntimeError("boom"))
    executed = []

    @framework.on("evt", filters=[bad_filter])
    async def cb_bad():
        executed.append("cb_bad")
        yield "bad"

    @framework.on("evt")
    async def cb_ok():
        executed.append("cb_ok")
        yield "item"

    items = [item async for item in framework.trigger_generator("evt")]
    assert items == ["item"]
    assert executed == ["cb_ok"]
