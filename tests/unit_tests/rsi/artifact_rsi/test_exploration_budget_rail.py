"""Tests for ExplorationBudgetRail: nudges the coding agent to stop
exploring and attempt an implementation once too many tool calls have
passed with no write under output/. See the module docstring for the
repeated failure pattern (environment/SDK exploration burning an entire
attempt's iteration budget before run.py ever gets written) this addresses.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from openjiuwen.rsi.artifact_rsi.paper_opt.auto_research.extensions.rails.exploration_budget_rail import (
    ExplorationBudgetRail,
    _is_output_write,
)


def _tool_call_ctx(tool_name: str, tool_args):
    return SimpleNamespace(inputs=SimpleNamespace(tool_name=tool_name, tool_args=tool_args))


def test_is_output_write_true_for_dict_args_with_output_segment():
    assert _is_output_write("write_file", {"file_path": "C:/run/output/run.py"})


def test_is_output_write_true_for_windows_backslash_path():
    assert _is_output_write("write_file", {"file_path": r"C:\run\output\run.py"})


def test_is_output_write_false_for_scratch_path():
    assert not _is_output_write("write_file", {"file_path": "C:/run/agent_workspace/scratch/probe.py"})


def test_is_output_write_false_for_non_write_tool():
    assert not _is_output_write("bash", {"file_path": "C:/run/output/run.py"})


def test_is_output_write_handles_object_args():
    args = SimpleNamespace(file_path="output/run.py")
    assert _is_output_write("edit_file", args)


@pytest.mark.asyncio
@pytest.mark.parametrize("as_json", [False, True])
async def test_output_write_resets_consecutive_count(as_json):
    # At runtime ``arguments`` is a raw JSON string, so both shapes must reset the count.
    write = {"file_path": "output/run.py"}
    steps = [("bash", {})] * 2 + [("write_file", json.dumps(write) if as_json else write)] + [("bash", {})] * 2
    rail = ExplorationBudgetRail(threshold=3)
    ctxs = [_push_ctx(name, args) for name, args in steps]
    for ctx in ctxs:
        await rail.after_tool_call(ctx)
    assert not any(ctx.push_steering.called for ctx in ctxs)  # never 3 non-writes in a row
    last = _push_ctx("bash", {})
    await rail.after_tool_call(last)
    last.push_steering.assert_called_once()


@pytest.mark.asyncio
async def test_after_tool_call_increments_for_non_output_write():
    rail = ExplorationBudgetRail(threshold=25)
    await rail.after_tool_call(_tool_call_ctx("bash", {"command": "ls"}))
    await rail.after_tool_call(_tool_call_ctx("write_file", {"file_path": "scratch/probe.py"}))
    assert rail._calls_since_write == 2


@pytest.mark.asyncio
async def test_after_tool_call_resets_on_output_write():
    rail = ExplorationBudgetRail(threshold=25)
    rail._calls_since_write = 10
    await rail.after_tool_call(_tool_call_ctx("write_file", {"file_path": "output/run.py"}))
    assert rail._calls_since_write == 0


def _push_ctx(tool_name: str, tool_args):
    ctx = _tool_call_ctx(tool_name, tool_args)
    ctx.push_steering = MagicMock()
    return ctx


@pytest.mark.asyncio
async def test_pushes_steering_when_threshold_reached():
    rail = ExplorationBudgetRail(threshold=3)
    rail.system_prompt_builder = MagicMock(language="cn")
    ctx = _push_ctx("bash", {"command": "ls"})

    for _ in range(3):
        await rail.after_tool_call(ctx)

    ctx.push_steering.assert_called_once()
    assert "3" in ctx.push_steering.call_args.args[0]


@pytest.mark.asyncio
async def test_no_steering_below_threshold():
    rail = ExplorationBudgetRail(threshold=25)
    ctx = _push_ctx("bash", {"command": "ls"})

    for _ in range(24):
        await rail.after_tool_call(ctx)

    ctx.push_steering.assert_not_called()


@pytest.mark.asyncio
async def test_steering_repeats_every_threshold_not_every_call():
    rail = ExplorationBudgetRail(threshold=2)
    ctx = _push_ctx("bash", {"command": "ls"})

    for _ in range(5):
        await rail.after_tool_call(ctx)

    # fired at call 2 and 4 only
    assert ctx.push_steering.call_count == 2


@pytest.mark.asyncio
async def test_output_write_resets_counter_and_does_not_push():
    rail = ExplorationBudgetRail(threshold=2)
    bash_ctx = _push_ctx("bash", {"command": "ls"})
    write_ctx = _push_ctx("write_file", {"file_path": "output/run.py"})

    await rail.after_tool_call(bash_ctx)
    await rail.after_tool_call(write_ctx)
    await rail.after_tool_call(bash_ctx)

    bash_ctx.push_steering.assert_not_called()
    write_ctx.push_steering.assert_not_called()


@pytest.mark.asyncio
async def test_system_prompt_builder_never_mutated():
    """Regression: mutating the system prompt mid-run busts the prompt cache."""
    rail = ExplorationBudgetRail(threshold=1)
    rail.system_prompt_builder = MagicMock(language="cn")
    ctx = _push_ctx("bash", {"command": "ls"})

    for _ in range(5):
        await rail.after_tool_call(ctx)

    rail.system_prompt_builder.add_section.assert_not_called()
    rail.system_prompt_builder.remove_section.assert_not_called()


@pytest.mark.asyncio
async def test_language_follows_system_prompt_builder():
    rail = ExplorationBudgetRail(threshold=1)
    rail.system_prompt_builder = MagicMock(language="en")
    ctx = _push_ctx("bash", {"command": "ls"})

    await rail.after_tool_call(ctx)

    assert "Exploration budget warning" in ctx.push_steering.call_args.args[0]


@pytest.mark.asyncio
async def test_defaults_to_cn_without_system_prompt_builder():
    rail = ExplorationBudgetRail(threshold=1)
    rail.system_prompt_builder = None
    ctx = _push_ctx("bash", {"command": "ls"})

    await rail.after_tool_call(ctx)  # must not raise

    assert "探索预算提醒" in ctx.push_steering.call_args.args[0]


def test_init_sets_system_prompt_builder_from_agent():
    rail = ExplorationBudgetRail()
    agent = SimpleNamespace(system_prompt_builder=MagicMock())

    rail.init(agent)

    assert rail.system_prompt_builder is agent.system_prompt_builder


def test_priority_is_90():
    assert ExplorationBudgetRail().priority == 90
