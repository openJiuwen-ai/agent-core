# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""
Tests for the per-callback breakdown of an event's chain.
"""

import asyncio

import pytest

from openjiuwen.core.runner.callback import framework as framework_module
from openjiuwen.core.runner.callback.errors import AbortError
from openjiuwen.core.runner.callback.framework import _callback_owner_name


class _RecordingLogger:
    """Logger double capturing the args of each call."""

    def __init__(self):
        self.info_records = []
        self.debug_records = []

    def info(self, msg, *args):
        self.info_records.append((msg, args))

    def debug(self, msg, *args):
        self.debug_records.append((msg, args))

    def warning(self, msg, *args, **kwargs):
        pass

    def error(self, msg, *args, **kwargs):
        pass


@pytest.fixture(name="chain_logger")
def _chain_logger(monkeypatch):
    recorder = _RecordingLogger()
    monkeypatch.setattr(framework_module, "runner_logger", recorder)
    return recorder


def _breakdowns(recorder):
    """Return the breakdown lines emitted at either level."""
    return [
        rec
        for rec in recorder.info_records + recorder.debug_records
        if "callbacks=" in rec[0]
    ]


class _SlowRail:
    """Rail double whose hook dominates the chain."""

    async def before_model_call(self):
        await asyncio.sleep(0.08)


class _FastRail:
    """Rail double whose hook is negligible."""

    async def before_model_call(self):
        await asyncio.sleep(0)


def test_owner_name_uses_the_rail_class():
    """A bound rail method must be named by its rail, not by the hook."""
    assert _callback_owner_name(_SlowRail().before_model_call) == "_SlowRail"


def test_owner_name_falls_back_for_plain_functions():
    """A module-level callback has no owner, so its own name identifies it."""

    async def standalone():
        return None

    assert _callback_owner_name(standalone) == "standalone"


@pytest.mark.asyncio
async def test_every_callback_appears_in_the_breakdown(framework, chain_logger):
    """The point of the line is telling a dozen rails apart."""
    framework.on("before_model_call")(_SlowRail().before_model_call)
    framework.on("before_model_call")(_FastRail().before_model_call)

    await framework.trigger("before_model_call")

    lines = _breakdowns(chain_logger)
    assert len(lines) == 1
    breakdown = lines[0][1][-1]
    assert "_SlowRail=" in breakdown
    assert "_FastRail=" in breakdown


@pytest.mark.asyncio
async def test_breakdown_is_ordered_slowest_first(framework, chain_logger):
    """The offender leads, so a long line does not have to be scanned."""
    framework.on("before_model_call")(_FastRail().before_model_call)
    framework.on("before_model_call")(_SlowRail().before_model_call)

    await framework.trigger("before_model_call")

    breakdown = _breakdowns(chain_logger)[0][1][-1]
    assert breakdown.startswith("_SlowRail=")


@pytest.mark.asyncio
async def test_slow_chain_is_reported_at_info(framework, chain_logger):
    """A chain over the bar must be visible without enabling debug logs."""
    framework.on("before_model_call")(_SlowRail().before_model_call)

    await framework.trigger("before_model_call")

    assert len(_breakdowns(chain_logger)) == 1
    assert any("callbacks=" in rec[0] for rec in chain_logger.info_records)


@pytest.mark.asyncio
async def test_cheap_chain_stays_at_debug(framework, chain_logger):
    """Ordinary events must not add an INFO line each."""
    framework.on("before_model_call")(_FastRail().before_model_call)

    await framework.trigger("before_model_call")

    assert not any("callbacks=" in rec[0] for rec in chain_logger.info_records)
    assert any("callbacks=" in rec[0] for rec in chain_logger.debug_records)


@pytest.mark.asyncio
async def test_event_without_callbacks_logs_nothing(framework, chain_logger):
    """An event nobody subscribes to must stay silent."""
    await framework.trigger("unsubscribed_event")

    assert _breakdowns(chain_logger) == []


@pytest.mark.asyncio
async def test_failing_callback_still_owns_its_share(framework, chain_logger):
    """A hook that fails slowly must not vanish from the accounting."""

    class _FailingRail:
        async def before_model_call(self):
            await asyncio.sleep(0.06)
            raise ValueError("boom")

    framework.on("before_model_call")(_FailingRail().before_model_call)

    await framework.trigger("before_model_call")

    breakdown = _breakdowns(chain_logger)[0][1][-1]
    assert "_FailingRail=" in breakdown


@pytest.mark.asyncio
async def test_aborted_chain_reports_what_ran(framework, chain_logger):
    """An aborted chain is exactly when the split matters most."""

    class _AbortingRail:
        async def before_model_call(self):
            raise AbortError(reason="stop here")

    framework.on("before_model_call")(_SlowRail().before_model_call)
    framework.on("before_model_call")(_AbortingRail().before_model_call)

    with pytest.raises(AbortError):
        await framework.trigger("before_model_call")

    breakdown = _breakdowns(chain_logger)[0][1][-1]
    assert "_SlowRail=" in breakdown


_NS = "agentA"
_BEFORE_MODEL = f"{_NS}_AgentCallbackEvent.BEFORE_MODEL_CALL"
_AFTER_INVOKE = f"{_NS}_AgentCallbackEvent.AFTER_INVOKE"


@pytest.fixture(autouse=True)
def _clear_rollups():
    framework_module._rollups.clear()
    yield
    framework_module._rollups.clear()


def _summaries(recorder):
    return [rec for rec in recorder.info_records if rec[0].startswith("[RailChainSummary]")]


class _QuickRail:

    async def hook(self):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_summary_covers_chains_below_the_breakdown_bar(framework, chain_logger):
    """Short chains never reach INFO on their own; the invoke summary must count them."""
    framework.on(_BEFORE_MODEL)(_QuickRail().hook)
    framework.on(_AFTER_INVOKE)(_QuickRail().hook)

    for _ in range(3):
        await framework.trigger(_BEFORE_MODEL)
    assert _summaries(chain_logger) == []

    await framework.trigger(_AFTER_INVOKE)

    lines = _summaries(chain_logger)
    assert len(lines) == 1
    namespace, body = lines[0][1]
    assert namespace == _NS
    assert "BEFORE_MODEL_CALL(n=3 " in body
    assert "AFTER_INVOKE(n=1 " in body
    assert "_QuickRail=" in body
    assert framework_module._rollups == {}


@pytest.mark.asyncio
async def test_nested_agent_does_not_flush_parent_rollup(framework, chain_logger):
    child_before = "agentB_AgentCallbackEvent.BEFORE_MODEL_CALL"
    child_after = "agentB_AgentCallbackEvent.AFTER_INVOKE"
    for event in (_BEFORE_MODEL, _AFTER_INVOKE, child_before, child_after):
        framework.on(event)(_QuickRail().hook)

    await framework.trigger(_BEFORE_MODEL)
    await framework.trigger(child_before)
    await framework.trigger(child_after)

    lines = _summaries(chain_logger)
    assert [rec[1][0] for rec in lines] == ["agentB"]
    assert len(framework_module._rollups) == 1

    await framework.trigger(_AFTER_INVOKE)
    assert [rec[1][0] for rec in _summaries(chain_logger)] == ["agentB", _NS]


@pytest.mark.asyncio
async def test_unfinished_invoke_does_not_leak_into_the_next_one(framework, chain_logger):
    before_invoke = f"{_NS}_AgentCallbackEvent.BEFORE_INVOKE"
    for event in (before_invoke, _BEFORE_MODEL, _AFTER_INVOKE):
        framework.on(event)(_QuickRail().hook)

    for event in (before_invoke, _BEFORE_MODEL, _BEFORE_MODEL):  # no AFTER_INVOKE
        await framework.trigger(event)
    for event in (before_invoke, _BEFORE_MODEL, _AFTER_INVOKE):
        await framework.trigger(event)

    body = _summaries(chain_logger)[0][1][1]
    assert "BEFORE_INVOKE(n=1 " in body
    assert "BEFORE_MODEL_CALL(n=1 " in body


def test_rollup_table_is_bounded(monkeypatch):
    monkeypatch.setattr(framework_module, "_MAX_TRACKED_ROLLUPS", 3)
    for index in range(5):
        framework_module._record_chain_for_invoke_summary(
            f"agent{index}_AgentCallbackEvent.BEFORE_MODEL_CALL", [("Rail", 0.001)]
        )
    assert len(framework_module._rollups) == 3


def test_split_event_name_handles_plain_events():
    assert framework_module._split_event_name("before_model_call") == ("", "before_model_call")
    assert framework_module._split_event_name(_BEFORE_MODEL) == (_NS, "BEFORE_MODEL_CALL")
