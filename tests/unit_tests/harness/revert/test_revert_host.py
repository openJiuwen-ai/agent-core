# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""What a host relies on: ``attach`` keeps the rails on the session's agent; one session per workspace per process."""
from __future__ import annotations

import asyncio
import os

import pytest

from openjiuwen.harness.revert import RevertEventKind, RevertStatus
from tests.unit_tests.fixtures.deep_agent_interrupts import run, scripted
from tests.unit_tests.harness.revert.support import agent, bash, manager, model, ops, revert, runner  # noqa: F401


def _count(deep_agent, rails) -> list[int]:
    configured = deep_agent.configured_rails()
    return [sum(1 for r in configured if r is rail) for rail in rails]


@pytest.mark.asyncio
async def test_attach_puts_the_rails_on_once_and_follows_a_rebuilt_agent(tmp_path, runner):
    ws = tmp_path / "ws"
    ws.mkdir()
    um = manager(tmp_path)
    first = agent(ws, None)
    await first.ensure_initialized()
    card = first.react_agent.ability_manager.get("bash")
    original_params = card.input_params.copy()
    original_parallel = card.parallel_safe
    await um.attach(first)
    await um.attach(first)
    assert _count(first, um.rails()) == [1, 1], "a later round does not put them on twice"

    assert "side_effect" in card.input_params["required"] and not card.parallel_safe
    await first.unregister_rail(um.rail())  # As a hot reload that drops it.
    assert card.input_params == original_params and card.parallel_safe == original_parallel
    await um.attach(first)
    assert _count(first, um.rails()) == [1, 1]
    with scripted(model(bash("printf 1 > one.txt", "c1"))):
        await run(first, "write one", "s1")

    rebuilt = agent(ws, None)
    await um.attach(rebuilt)
    assert _count(first, um.rails()) == [0, 0] and _count(rebuilt, um.rails()) == [1, 1]
    with scripted(model(bash("printf 2 > two.txt", "c2"))):
        await run(rebuilt, "write two", "s1")

    listed = await ops(um)
    assert [view.files for view in listed.values()] == [["two.txt"], ["one.txt"]], "the records continue"
    _, result = await revert(um, [1])
    assert result.status == RevertStatus.COMPLETED and not (ws / "one.txt").exists()


@pytest.mark.asyncio
async def test_a_second_manager_in_the_process_does_not_record_the_same_workspace(tmp_path, runner):
    ws = tmp_path / "ws"
    ws.mkdir()
    events = []
    first, second = manager(tmp_path), manager(tmp_path, on_event=events.append)
    with scripted(model(bash("printf 1 > one.txt", "c1"))):
        await run(agent(ws, first), "first", "s1")
    with scripted(model(bash("printf 2 > two.txt", "c2"))):
        await run(agent(ws, second), "second", "s2")

    assert (ws / "two.txt").read_text() == "2", "the second session's round still runs"
    assert await second.list_rounds("s2") == [], "but nothing of it is recorded"
    [refusal] = [e for e in events if e.kind == RevertEventKind.UNAVAILABLE]
    assert refusal.detail == "session s1 already has revert on in this workspace"

    assert first.release_session("s1")
    with scripted(model(bash("printf 3 > three.txt", "c3"))):
        await run(agent(ws, second), "third", "s2")
    assert [op.files for r in await second.list_rounds("s2") for op in r.operations] == [["three.txt"]]


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "posix", reason="the shell command is POSIX")
async def test_a_release_while_the_round_runs_keeps_the_workspace(tmp_path, runner):
    """A host may release when it turns down a stale confirmation mid-round
    (B_20261209_1025_revert-release-during-round): the round still runs there, so the workspace stays held."""
    ws = tmp_path / "ws"
    ws.mkdir()
    first, second = manager(tmp_path), manager(tmp_path)
    wait = "printf A > a.txt && for i in $(seq 200); do [ -f go ] && break; sleep 0.05; done"
    with scripted(model(bash(wait, "a1"), bash("printf B > b.txt", "b1"))):
        holder = asyncio.create_task(run(agent(ws, first), "write a", "s1"))
        for _ in range(500):
            if (ws / "a.txt").exists():
                break
            await asyncio.sleep(0.02)
        assert not first.release_session("s1"), "its round still runs"
        await run(agent(ws, second), "write b", "s2")
        (ws / "go").touch()
        await holder
    assert await second.list_rounds("s2") == [], "the other session did not take the workspace"
    assert first.release_session("s1"), "between rounds it lets go"
