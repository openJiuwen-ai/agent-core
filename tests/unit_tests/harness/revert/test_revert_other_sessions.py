# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""A call that overlaps another session's call in the same workspace reverts none of what its scans saw
(B_20261209_0954_revert-other-session-calls).

One session holds the workspace and records; the other still runs its tools there,
unrecorded. The scans around the holder's call cannot tell whose a change is, so a
call that ran while the other session's call ran keeps its changes listed but
reverts none of them, chosen or taken along. A call of the holder that overlaps
nothing is reverted as before, and the other session records once it holds the
workspace.

What such a call saw stays when an earlier call is reverted, too: deleting a directory
the earlier call made, or writing back a file, would take the other session's work
with it (B_20261209_1044_revert-keep-other-session-files).
"""
from __future__ import annotations

import asyncio
import os

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.harness.revert import RevertStatus
from openjiuwen.harness.revert.lock import overlapped
from openjiuwen.harness.revert.reasons import OTHER_SESSION_CALLS, OTHER_SESSION_INSIDE
from tests.unit_tests.fixtures.deep_agent_interrupts import run, scripted
from tests.unit_tests.harness.revert.support import agent, bash, manager, model, ops, revert, runner  # noqa: F401

pytestmark = pytest.mark.skipif(os.name != "posix", reason="the shell commands are POSIX")

WAIT_FOR_B = "for i in $(seq 200); do [ -f b.txt ] && break; sleep 0.05; done"
"""Keeps the holder's call running until the other session has written, at most 10 seconds."""


async def _appears(path) -> None:
    for _ in range(500):
        if path.exists():
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"{path} did not appear")


async def _overlap(ws, holder_agent, other_manager, command: str) -> None:
    """The holder runs ``command`` and waits; meanwhile the other session writes ``b.txt``."""
    with scripted(model(bash(f"{command} && {WAIT_FOR_B}", "a1"), bash("printf B > b.txt", "b1"))):
        holder = asyncio.create_task(run(holder_agent, "write a", "s1"))
        await _appears(ws / "a.txt")
        await run(agent(ws, other_manager), "write b", "s2")
        await holder


def test_calls_overlap_when_one_runs_at_the_start_or_one_starts_between():
    assert overlapped((1, 3), (0, 3)), "running when the call started"
    assert overlapped((0, 3), (0, 4)), "started and ended while it ran"
    assert not overlapped((0, 3), (0, 3))


@pytest.mark.asyncio
async def test_an_overlapping_call_is_listed_but_not_reverted_and_the_other_files_stay(tmp_path, runner):
    ws = tmp_path / "ws"
    ws.mkdir()
    first, second = manager(tmp_path), manager(tmp_path)
    holder = agent(ws, first)
    await _overlap(ws, holder, second, "printf A > a.txt")
    assert (ws / "b.txt").read_text() == "B" and await second.list_rounds("s2") == []

    [view] = (await ops(first)).values()
    assert view.files == ["a.txt", "b.txt"] and not view.revertible
    assert OTHER_SESSION_CALLS in view.reason
    with pytest.raises(BaseError, match="another session ran tools"):
        await first.plan_revert("s1", [1])

    with scripted(model(bash("printf 2 > two.txt", "a2"))):  # Nothing else runs: reverted as before.
        await run(holder, "write two", "s1")
    _, result = await revert(first, [2])
    assert result.status == RevertStatus.COMPLETED and not (ws / "two.txt").exists()
    assert (ws / "a.txt").exists() and (ws / "b.txt").exists()

    assert first.release_session("s1")
    with scripted(model(bash("printf C > c.txt", "b2"))):
        await run(agent(ws, second), "write c", "s2")
    [[recorded]] = [[op.files for op in r.operations] for r in await second.list_rounds("s2")]
    assert recorded == ["c.txt"], "the other session records once it holds the workspace"


@pytest.mark.asyncio
async def test_an_overlapping_call_taken_along_reverts_none_of_what_it_saw(tmp_path, runner):
    ws = tmp_path / "ws"
    ws.mkdir()
    first, second = manager(tmp_path), manager(tmp_path)
    holder = agent(ws, first)
    with scripted(model(bash("printf 0 > a.txt && printf 1 > one.txt", "a0"))):
        await run(holder, "start a", "s1")
    (ws / "a.txt").unlink()  # So the overlapping call's write is what _overlap waits for.
    await _overlap(ws, holder, second, "printf A > a.txt")

    plan, result = await revert(first, [1])
    assert [op.op_id for op in plan.operations] == [2, 1], "the overlapping call is taken along"
    taken, chosen = plan.operations
    assert taken.actions == [] and taken.blockers == [OTHER_SESSION_CALLS]
    assert [a.target for a in chosen.actions] == ["one.txt"], "a.txt was written again while the other session ran"
    assert chosen.blockers == [OTHER_SESSION_INSIDE.format(path="a.txt")]
    assert result.status == RevertStatus.PARTIAL and not (ws / "one.txt").exists()
    assert (ws / "a.txt").read_text() == "A" and (ws / "b.txt").read_text() == "B", "what the overlap saw stays"


@pytest.mark.asyncio
async def test_a_cancelled_round_of_the_other_session_does_not_mark_later_calls(tmp_path, runner):
    ws = tmp_path / "ws"
    ws.mkdir()
    first, second = manager(tmp_path), manager(tmp_path)
    with scripted(model(bash("printf 1 > one.txt", "a1"))):
        await run(agent(ws, first), "one", "s1")
    other = agent(ws, second)
    with scripted(model(bash("sleep 5", "b1"))):
        task = asyncio.create_task(run(other, "sleep", "s2"))
        for _ in range(250):
            if second._other_calls:
                break
            await asyncio.sleep(0.02)
        assert first._workspace_lock.other_calls()[0] == 1
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)  # The runner may end the round itself.
    assert first._workspace_lock.other_calls()[0] == 0, "its round ended, and the call with it"


@pytest.mark.asyncio
async def test_a_directory_holding_the_other_session_s_file_is_not_deleted(tmp_path, runner):
    """#1 made ``reports``; while #2 wrote ``reports/a.txt`` the other session wrote ``reports/b.txt`` (B_20261209_1044_revert-keep-other-session-files)."""
    ws = tmp_path / "ws"
    ws.mkdir()
    first, second = manager(tmp_path), manager(tmp_path)
    holder = agent(ws, first)
    with scripted(model(bash("mkdir reports && printf 1 > one.txt", "a0"))):
        await run(holder, "make reports", "s1")
    wait = "for i in $(seq 200); do [ -f reports/b.txt ] && break; sleep 0.05; done"
    with scripted(model(bash(f"printf A > reports/a.txt && {wait}", "a1"), bash("printf B > reports/b.txt", "b1"))):
        task = asyncio.create_task(run(holder, "write a", "s1"))
        await _appears(ws / "reports/a.txt")
        await run(agent(ws, second), "write b", "s2")
        await task

    inside = OTHER_SESSION_INSIDE.format(path="reports")
    listed = await first.list_rounds("s1")
    [made] = [op for r in listed for op in r.operations if op.op_id == 1]
    assert made.revertible and made.reasons == [inside] and made.revert == ["delete one.txt"]
    plan, result = await revert(first, [1])
    chosen = next(op for op in plan.operations if op.op_id == 1)
    assert [a.target for a in chosen.actions] == ["one.txt"] and chosen.blockers == [inside]
    assert result.status == RevertStatus.PARTIAL and not (ws / "one.txt").exists()
    assert sorted(p.name for p in (ws / "reports").iterdir()) == ["a.txt", "b.txt"], "both files stay"
    [done] = [op for r in await first.list_rounds("s1") for op in r.operations if op.op_id == 1]
    assert done.reverted_partly and not done.revertible, "what a partial revert left is not reverted later"


@pytest.mark.asyncio
async def test_the_directory_is_deleted_once_what_the_overlap_saw_is_gone(tmp_path, runner):
    ws = tmp_path / "ws"
    ws.mkdir()
    first, second = manager(tmp_path), manager(tmp_path)
    holder = agent(ws, first)
    with scripted(model(bash("mkdir reports", "a0"))):
        await run(holder, "make reports", "s1")
    wait = "for i in $(seq 200); do [ -f reports/b.txt ] && break; sleep 0.05; done"
    with scripted(model(bash(f"printf A > reports/a.txt && {wait}", "a1"), bash("printf B > reports/b.txt", "b1"))):
        task = asyncio.create_task(run(holder, "write a", "s1"))
        await _appears(ws / "reports/a.txt")
        await run(agent(ws, second), "write b", "s2")
        await task
    with pytest.raises(BaseError, match="reports is left as it is"):
        await first.plan_revert("s1", [1])

    for name in ("a.txt", "b.txt"):  # A person sorts out whose they were.
        (ws / "reports" / name).unlink()
    (ws / "reports" / "note.txt").write_text("mine")  # Not seen by an overlapping call: deleted with it.
    plan, result = await revert(first, [1])
    chosen = next(op for op in plan.operations if op.op_id == 1)
    assert chosen.blockers == [] and not (ws / "reports").exists()
    assert result.status == RevertStatus.PARTIAL, "#2 is taken along and reverts none of what it saw"
    [delete] = chosen.actions
    assert "reports/note.txt" in delete.overwrites, "a later addition is flagged, as without another session"
