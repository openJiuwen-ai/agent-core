# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""
Tests that AsyncCallbackFramework.trigger_transform honours callback filters
and the ``once`` flag, consistently with trigger() (issue #2730).
"""

import pytest

from openjiuwen.core.runner.callback import (
    AsyncCallbackFramework,
    ConditionalFilter,
    FilterAction,
    ParamModifyFilter,
)
from openjiuwen.core.runner.callback.decorator import _TRANSFORM_NOOP


@pytest.fixture
def framework():
    return AsyncCallbackFramework(enable_metrics=False, enable_logging=False)


def _run_id_is(target):
    return ConditionalFilter(condition=lambda event, callback, *args, **kwargs: kwargs.get("run_id") == target)


@pytest.mark.asyncio
async def test_transform_io_skips_non_matching_filtered_callbacks(framework):
    """Per-run filters must keep another run's transform from overwriting."""

    @framework.on("llm_input", callback_type="transform", priority=10, filters=[_run_id_is("run_a")])
    async def cb_a(*args, **kwargs):
        return args, {**kwargs, "prompt": "from_a"}

    @framework.on("llm_input", callback_type="transform", priority=0, filters=[_run_id_is("run_b")])
    async def cb_b(*args, **kwargs):
        return args, {**kwargs, "prompt": "from_b"}

    @framework.transform_io(input_event="llm_input")
    async def invoke(run_id: str, prompt: str = "orig"):
        return f"{run_id}:{prompt}"

    assert await invoke(run_id="run_a") == "run_a:from_a"
    assert await invoke(run_id="run_b") == "run_b:from_b"


@pytest.mark.asyncio
async def test_trigger_transform_returns_noop_when_all_callbacks_skipped(framework):
    calls = []

    @framework.on("ev", callback_type="transform", filters=[_run_id_is("run_a")])
    async def cb(*args, **kwargs):
        calls.append(kwargs.get("run_id"))
        return "changed"

    assert await framework.trigger_transform("ev", run_id="run_c") is _TRANSFORM_NOOP
    assert calls == []
    assert await framework.trigger_transform("ev", run_id="run_a") == "changed"


@pytest.mark.asyncio
async def test_trigger_transform_stop_filter_keeps_earlier_result(framework):
    order = []

    @framework.on("ev", callback_type="transform", priority=10)
    async def first(*args, **kwargs):
        order.append("first")
        return "first"

    stop = ConditionalFilter(condition=lambda *a, **k: False, action_on_false=FilterAction.STOP)

    @framework.on("ev", callback_type="transform", priority=5, filters=[stop])
    async def second(*args, **kwargs):
        order.append("second")
        return "second"

    @framework.on("ev", callback_type="transform", priority=0)
    async def third(*args, **kwargs):
        order.append("third")
        return "third"

    assert await framework.trigger_transform("ev") == "first"
    assert order == ["first"]


@pytest.mark.asyncio
async def test_trigger_transform_stop_filter_before_any_callback_returns_noop(framework):
    stop = ConditionalFilter(condition=lambda *a, **k: False, action_on_false=FilterAction.STOP)

    @framework.on("ev", callback_type="transform", filters=[stop])
    async def cb(*args, **kwargs):
        return "changed"

    assert await framework.trigger_transform("ev") is _TRANSFORM_NOOP


@pytest.mark.asyncio
async def test_trigger_transform_applies_modify_filter(framework):
    seen = {}

    def modifier(*args, **kwargs):
        return args, {**kwargs, "value": kwargs.get("value", 0) * 2}

    @framework.on("ev", callback_type="transform", filters=[ParamModifyFilter(modifier)])
    async def cb(*args, **kwargs):
        seen.update(kwargs)
        return kwargs.get("value")

    assert await framework.trigger_transform("ev", value=3) == 6
    assert seen["value"] == 6


@pytest.mark.asyncio
async def test_trigger_transform_disables_once_callback_after_execution(framework):
    calls = []

    @framework.on("ev", callback_type="transform", once=True)
    async def once_cb(*args, **kwargs):
        calls.append(1)
        return "once"

    assert await framework.trigger_transform("ev") == "once"
    assert await framework.trigger_transform("ev") is _TRANSFORM_NOOP
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_trigger_transform_skipped_once_callback_stays_enabled(framework):
    calls = []

    @framework.on("ev", callback_type="transform", once=True, filters=[_run_id_is("run_a")])
    async def once_cb(*args, **kwargs):
        calls.append(kwargs.get("run_id"))
        return "once"

    assert await framework.trigger_transform("ev", run_id="run_b") is _TRANSFORM_NOOP
    assert await framework.trigger_transform("ev", run_id="run_a") == "once"
    assert await framework.trigger_transform("ev", run_id="run_a") is _TRANSFORM_NOOP
    assert calls == ["run_a"]


@pytest.mark.asyncio
async def test_trigger_transform_without_filters_unchanged(framework):
    @framework.on("ev", callback_type="transform", priority=1)
    async def cb1(*args, **kwargs):
        return "one"

    @framework.on("ev", callback_type="transform", priority=0)
    async def cb2(*args, **kwargs):
        return "two"

    assert await framework.trigger_transform("ev") == "two"
    assert await framework.trigger_transform("other") is _TRANSFORM_NOOP


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "failure", "cancel"])
async def test_once_transform_claim_survives_overlap_and_failure(outcome: str) -> None:
    """A once callback is consumed on invocation, even if it fails or is cancelled."""
    import asyncio

    framework = AsyncCallbackFramework(enable_metrics=False, enable_logging=False)
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = []

    @framework.on("ev", callback_type="transform", once=True)
    async def callback() -> str:
        calls.append(1)
        entered.set()
        await release.wait()
        if outcome == "failure":
            raise ValueError("callback failed")
        return "changed"

    first = asyncio.create_task(framework.trigger_transform("ev"))
    await asyncio.wait_for(entered.wait(), timeout=1)
    try:
        assert await framework.trigger_transform("ev") is _TRANSFORM_NOOP
    finally:
        if outcome == "cancel":
            first.cancel()
        release.set()
        if outcome == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await first
        elif outcome == "failure":
            with pytest.raises(ValueError, match="callback failed"):
                await first
        else:
            assert await first == "changed"
    assert await framework.trigger_transform("ev") is _TRANSFORM_NOOP
    assert calls == [1]
