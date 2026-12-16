# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Calls whose effect was not fully read, and directories whose permissions changed.

- A file outside the workspace that is over the size cap after the call is still put back from its
  backup before the call; only a later change to it cannot be named.
- A directory that only got other permissions gets them back; the revert counts as done only once
  they read back as before.
"""
from __future__ import annotations

import os
import stat

import pytest

from openjiuwen.harness.revert import ActionKind, EffectOutcome, RevertEventKind, RevertStatus
from openjiuwen.harness.revert.tool import render_plan
from tests.unit_tests.fixtures.deep_agent_interrupts import run, scripted
from tests.unit_tests.harness.revert.support import (  # noqa: F401
    agent,
    bash,
    calls,
    manager,
    model,
    ops,
    revert,
    rounds_of,
    runner,
)

pytestmark = pytest.mark.skipif(os.name != "posix", reason="the shell commands and permission bits are POSIX")

A_32 = "ABCDEFGHIJKLMNOPQRSTUVWXYZ012345"
B_33 = A_32 + "6"


def _mode(path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


def _notes_in(request) -> list[str]:
    texts = [str(m.get("content") if isinstance(m, dict) else getattr(m, "content", "")) for m in request]
    return [text for text in texts if text.startswith(("[撤销]", "[Revert]"))]


@pytest.mark.asyncio
async def test_an_outside_file_over_the_cap_after_the_call_is_still_put_back(tmp_path, runner):
    ws, outside = tmp_path / "ws", tmp_path / "outside"
    ws.mkdir()
    outside.mkdir()
    a, b = outside / "a.txt", outside / "b.txt"
    um = manager(tmp_path, file_size_cap=32)
    llm = model()
    rounds_of(llm, [calls(("write_file", {"file_path": str(a), "content": A_32}, "c1"))],
              [calls(("write_file", {"file_path": str(b), "content": B_33}, "c2"))])
    with scripted(llm):
        ag = agent(ws, um)
        await run(ag, "write a", "s1")
        await run(ag, "write b", "s1")
    assert (a.stat().st_size, b.stat().st_size) == (32, 33)

    listed = await ops(um)
    first, second = listed[str(a)], listed[str(b)]
    assert first.revertible and first.revert == [f"put back {a}"]
    assert second.revertible and second.revert == [f"put back {b}"] and not second.reason
    record = {r.op_id: r for r in await um._revert_store().ops("s1")}[2]
    [backup] = record.external_backups
    assert backup.before is None and backup.after_error == "larger than 32 bytes" and not backup.after_taken
    assert [(c.kind.value, c.key) for c in record.changes] == [("external", str(b))]

    b.write_text(B_33 + "mine")  # Someone changes it; with nothing recorded after the call, it cannot be named.
    plan, result = await revert(um, [2])
    assert plan.changed_after == [] and result.status == RevertStatus.COMPLETED
    assert not b.exists() and a.read_text() == A_32
    [action] = plan.operations[0].actions
    assert action.unchecked == "larger than 32 bytes" and not action.overwrites, "said instead of named"
    card = render_plan(plan, "cn")
    assert f"调用后的状态没有记下，无法确认之后有没有人改动，撤销仍会恢复到调用前：{b}（超过 32 字节）" in card
    assert f"the revert still puts them back to before the call: {b} (larger than 32 bytes)" in render_plan(plan)
    assert f"调用后的状态没有记下，无法确认是否覆盖了之后的人为改动：{b}（超过 32 字节）" in result.note


@pytest.mark.asyncio
async def test_an_outside_file_under_the_cap_is_still_put_back(tmp_path, runner):
    ws, outside = tmp_path / "ws", tmp_path / "outside"
    ws.mkdir()
    outside.mkdir()
    a = outside / "a.txt"
    um = manager(tmp_path, file_size_cap=33)
    with scripted(model(calls(("write_file", {"file_path": str(a), "content": B_33}, "c1")))):
        await run(agent(ws, um), "write a", "s1")
    [view] = (await ops(um)).values()
    assert view.revertible
    _, result = await revert(um, [1])
    assert result.status == RevertStatus.COMPLETED and not a.exists()


def _archive(ws):
    archive = ws / "archive"
    archive.mkdir()
    ledger = archive / "ledger.txt"
    ledger.write_text("ledger line 1\nledger line 2\n")
    ledger.chmod(0o640)
    archive.chmod(0o755)
    return archive, ledger


@pytest.mark.asyncio
async def test_a_directory_that_only_got_other_permissions_gets_them_back(tmp_path, runner):
    ws = tmp_path / "ws"
    ws.mkdir()
    archive, ledger = _archive(ws)
    um = manager(tmp_path)
    llm = model()
    rounds_of(llm, [bash("chmod 0700 archive", "c1")], [])
    with scripted(llm):
        ag = agent(ws, um)
        await run(ag, "lock the archive", "s1")
        assert _mode(archive) == 0o700
        [view] = (await ops(um)).values()
        assert view.revertible and view.revert == ["restore the permissions of archive: 0700 → 0755"]

        plan, result = await revert(um, [1])
        await run(ag, "what changed?", "s1")

    [action] = plan.operations[0].actions
    assert (action.kind, action.target, action.detail) == (ActionKind.MODE, "archive", "0700 → 0755")
    assert plan.operations[0].blockers == []
    assert _mode(archive) == 0o755
    assert ledger.read_text() == "ledger line 1\nledger line 2\n" and _mode(ledger) == 0o640, "only the directory"
    [done] = result.operations[0].actions
    assert done.outcome == EffectOutcome.REVERTED
    assert result.status == RevertStatus.COMPLETED
    cn = result.note.startswith("[撤销]")
    assert ("已恢复 archive/ 权限：0700 → 0755" if cn else "restored the permissions of archive/: 0700 → 0755") \
        in result.note
    assert ("无需动作" if cn else "nothing to do") not in result.note
    [note] = _notes_in(llm.call_history[-1])
    assert note == result.note, "the model is told the same"


@pytest.mark.parametrize("chmod, reason", [
    ("raise", "chmod failed: Operation not permitted"),
    ("ignore", "its permissions read 0700 after chmod, not 0755"),
])
@pytest.mark.asyncio
async def test_a_permission_restore_that_does_not_take_is_reported_as_failed(tmp_path, runner, monkeypatch,
                                                                              chmod, reason):
    ws = tmp_path / "ws"
    ws.mkdir()
    archive, _ledger = _archive(ws)
    events = []

    async def on_event(event):
        events.append(event.kind)

    um = manager(tmp_path, on_event=on_event)
    llm = model()
    rounds_of(llm, [bash("chmod 0700 archive", "c1")], [])
    chmod_api = "chmod"
    real_chmod = getattr(os, chmod_api)

    def stuck_chmod(path, mode, *args, **kwargs):
        if not os.path.samestat(os.stat(path, dir_fd=kwargs.get("dir_fd")), archive.stat()):
            return real_chmod(path, mode, *args, **kwargs)
        if chmod == "raise":
            raise PermissionError(1, "Operation not permitted", str(archive))
        return None  # Claims success, changes nothing.

    with scripted(llm):
        ag = agent(ws, um)
        await run(ag, "lock the archive", "s1")
        monkeypatch.setattr(os, chmod_api, stuck_chmod)
        _, result = await revert(um, [1])
        monkeypatch.undo()
        await run(ag, "what changed?", "s1")

    assert _mode(archive) == 0o700
    [action] = result.operations[0].actions
    assert (action.outcome, action.message) == (EffectOutcome.FAILED, reason)
    assert not result.operations[0].reverted and result.status == RevertStatus.PARTIAL
    cn = result.note.startswith("[撤销]")
    expected = (f"没有完成：恢复 archive/ 权限：0700 → 0755（{reason}）" if cn
                else f"not done: restore the permissions of archive/: 0700 → 0755 ({reason})")
    assert expected in result.note
    assert ("整体结果：部分完成" if cn else "Overall: partly done") in result.note
    [note] = _notes_in(llm.call_history[-1])
    assert note == result.note
    view = (await ops(um))["chmod 0700 archive"]
    assert view.reverted_by is None and view.revertible, "it can be reverted again once the cause is fixed"
    assert RevertEventKind.REVERT_PARTIAL in events and RevertEventKind.REVERT_APPLIED not in events


@pytest.mark.asyncio
async def test_an_outside_path_unread_after_a_call_taken_along_goes_back_to_before_the_first(tmp_path, runner):
    ws, outside = tmp_path / "ws", tmp_path / "outside"
    ws.mkdir()
    outside.mkdir()
    b = outside / "b.txt"
    um = manager(tmp_path, file_size_cap=32)
    llm = model()
    rounds_of(llm, [calls(("write_file", {"file_path": str(b), "content": A_32}, "c1"))],
              [bash(f"printf %s {B_33} > {b}", "c2", external=[str(b)])])  # write_file must read it first.
    with scripted(llm):
        ag = agent(ws, um)
        await run(ag, "write b", "s1")
        await run(ag, "write b again", "s1")

    plan, result = await revert(um, [1])
    later = next(op for op in plan.operations if op.op_id == 2)
    assert later.pulled_in and later.pulled_by == 1 and later.shared == [str(b)]
    assert [(a.kind.value, a.target) for a in later.actions] == [("external", str(b))] and not later.blockers
    assert plan.changed_after == [], "the second call's write is the agent's, not someone's later change"
    assert later.actions[0].unchecked == "larger than 32 bytes"
    first = next(op for op in plan.operations if op.op_id == 1)
    assert not any(a.unchecked for a in first.actions), "the newest call on a path decides what it should hold"
    assert not b.exists() and result.status == RevertStatus.COMPLETED
