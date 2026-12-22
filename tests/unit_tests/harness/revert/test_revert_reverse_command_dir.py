# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""A reverse command the model gave runs in the directory its call ran in.

The call's directory is resolved as the shell resolves it: an absolute ``workdir``, a
relative one against the agent's current directory, or without one that directory. When
the directory is gone, or the record does not say which it was (an older record, or a
``workdir`` the bash tool refused, so the call may not have run anywhere), the reverse
command is not run and the revert says why.

``local-cache`` stands in for a tool whose effect depends on the directory it runs in:
it keeps one cache file per directory, outside the workspace, so a file restore cannot
hide which directory the reverse command ran in.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.harness.revert import ActionKind, EffectOutcome, RevertStatus
from openjiuwen.harness.revert.reasons import FAILED_CALL_COMMAND
from openjiuwen.harness.revert.manager import _call_cwd
from tests.unit_tests.fixtures.deep_agent_interrupts import run, scripted
from tests.unit_tests.harness.revert.support import (  # noqa: F401
    agent,
    bash,
    manager,
    model,
    ops,
    revert,
    runner,
    script,
)

pytestmark = pytest.mark.skipif(os.name != "posix", reason="the shell commands and fakes are POSIX")

LOCAL_CACHE = r"""#!/bin/sh
here="$(pwd -P)"
echo "$1 $here" >> "$LOCAL_CACHE_STORE/trace"
key="$(printf '%s' "$here" | tr '/' '_')"
case "$1" in
  create) echo "cache of $here" > "$LOCAL_CACHE_STORE/$key" ;;
  clear) rm -f "$LOCAL_CACHE_STORE/$key" ;;
  *) exit 1 ;;
esac
"""

ROOT_MARKER = b"made before the session \xe2\x80\x94 keep me\n"


class _Cache:
    """The ``local-cache`` store: a cache per directory, and the directories each run saw."""

    def __init__(self, tmp_path: Path, monkeypatch):
        self.store = tmp_path / "cache-store"
        self.store.mkdir()
        script(tmp_path / "bin/local-cache", LOCAL_CACHE)
        monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setenv("LOCAL_CACHE_STORE", str(self.store))

    def file(self, directory: Path) -> Path:
        return self.store / str(directory.resolve()).replace("/", "_")

    def trace(self) -> list[str]:
        path = self.store / "trace"
        return path.read_text().splitlines() if path.exists() else []


def _project(tmp_path: Path, cache: _Cache) -> tuple[Path, Path]:
    ws = tmp_path / "project"
    (ws / "inventory").mkdir(parents=True)
    (ws / "work").mkdir()
    cache.file(ws).write_bytes(ROOT_MARKER)
    return ws, ws / "inventory"


@pytest.mark.asyncio
@pytest.mark.parametrize("form", ["absolute", "relative", "omitted"])
async def test_a_reverse_command_runs_in_the_directory_its_call_ran_in(tmp_path, runner, monkeypatch, form):
    cache = _Cache(tmp_path, monkeypatch)
    ws, inventory = _project(tmp_path, cache)
    # Relative to the agent's current directory, which is not the workspace root (as in a swarm chat).
    workdir = {"absolute": str(inventory), "relative": "../inventory", "omitted": None}[form]
    cwd = ws / "work" if form != "omitted" else inventory
    extra = {"workdir": workdir} if workdir else {}
    monkeypatch.chdir(cwd)  # The bash tool checks a relative workdir against the process directory too.
    um = manager(tmp_path)
    with scripted(model(bash("local-cache create", "c1", side_effect="reversible", reverse="local-cache clear",
                             **extra))):
        await run(agent(ws, um, cwd=str(cwd)), "make a cache", "s1")
    assert cache.trace() == [f"create {inventory.resolve()}"]
    assert cache.file(inventory).exists()

    plan, result = await revert(um, [1])
    [action] = plan.operations[0].actions
    assert action.kind == ActionKind.COMMAND and action.target == "local-cache clear"
    assert action.detail == f"given by the model; runs in {inventory.resolve()}"
    assert result.status == RevertStatus.COMPLETED
    assert cache.trace() == [f"create {inventory.resolve()}", f"clear {inventory.resolve()}"], "both in inventory/"
    assert not cache.file(inventory).exists()
    assert cache.file(ws).read_bytes() == ROOT_MARKER, "the root's cache is untouched"


def test_the_call_directory_is_resolved_against_the_agent_directory_not_the_process_one(tmp_path, monkeypatch):
    from openjiuwen.core.sys_operation.cwd import init_cwd

    agent_dir, process_dir = tmp_path / "agent", tmp_path / "process"
    (agent_dir / "sub").mkdir(parents=True)
    (agent_dir / "only-here").mkdir()
    (process_dir / "sub").mkdir(parents=True)  # The bash tool checks a relative workdir here first.
    monkeypatch.chdir(process_dir)
    init_cwd(str(agent_dir))
    assert _call_cwd({"workdir": "sub"}) == (agent_dir / "sub").resolve()
    assert _call_cwd({"workdir": str(process_dir)}) == process_dir.resolve()
    assert _call_cwd({"workdir": "  "}) == agent_dir.resolve()
    assert _call_cwd({}) == agent_dir.resolve()
    assert _call_cwd({"workdir": "only-here"}) is None, "refused by one path of the tool, run by the other"
    assert _call_cwd({"workdir": str(tmp_path / "missing")}) is None


@pytest.mark.asyncio
async def test_a_reverse_command_whose_directory_is_gone_is_not_run(tmp_path, runner, monkeypatch):
    cache = _Cache(tmp_path, monkeypatch)
    ws, _ = _project(tmp_path, cache)
    gone = ws / "gone"
    gone.mkdir()
    um = manager(tmp_path)
    with scripted(model(bash("local-cache create", "c1", side_effect="reversible", reverse="local-cache clear",
                             workdir=str(gone)))):
        await run(agent(ws, um), "make a cache", "s1")
    assert cache.file(gone).exists()
    gone.rmdir()

    _, result = await revert(um, [1])
    [action] = result.operations[0].actions
    assert action.outcome == EffectOutcome.FAILED
    assert action.message == (f"the directory the call ran in, {gone.resolve()}, no longer exists, "
                              "so its reverse command was not run")
    assert result.status == RevertStatus.PARTIAL
    assert "没有完成" in result.note and "no longer exists" in result.note
    assert cache.trace() == [f"create {gone.resolve()}"], "it ran nowhere else"
    assert cache.file(ws).read_bytes() == ROOT_MARKER
    view = {view.op_id: view for view in (await ops(um)).values()}[1]
    assert view.revertible and view.reverted_by is None, "it can be tried again"


@pytest.mark.asyncio
async def test_a_reverse_command_of_a_call_whose_relative_workdir_was_refused_is_not_run(tmp_path, runner, monkeypatch):
    cache = _Cache(tmp_path, monkeypatch)
    ws, inventory = _project(tmp_path, cache)
    elsewhere = tmp_path / "server"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)  # The process runs elsewhere, as a server does: ../inventory is not there.
    (cache.file(inventory)).write_bytes(b"made by someone else\n")
    um = manager(tmp_path)
    with scripted(model(bash("local-cache create", "c1", side_effect="reversible", reverse="local-cache clear",
                             workdir="../inventory"))):
        await run(agent(ws, um, cwd=str(ws / "work")), "make a cache", "s1")
    assert cache.trace() == [], "the bash tool refused the workdir"

    [view] = (await um.list_rounds("s1"))[0].operations
    assert not view.revertible and FAILED_CALL_COMMAND in view.reason, "a failed call keeps no reverse command"
    with pytest.raises(BaseError, match="cannot be reverted"):
        await um.plan_revert("s1", [1])
    assert cache.trace() == [], "not run in inventory/, where the call never ran"
    assert cache.file(inventory).read_bytes() == b"made by someone else\n"
    assert cache.file(ws).read_bytes() == ROOT_MARKER


@pytest.mark.asyncio
async def test_a_reverse_command_of_an_older_record_without_its_directory_is_not_run(tmp_path, runner, monkeypatch):
    cache = _Cache(tmp_path, monkeypatch)
    ws, inventory = _project(tmp_path, cache)
    um = manager(tmp_path)
    with scripted(model(bash("local-cache create", "c1", side_effect="reversible", reverse="local-cache clear",
                             workdir=str(inventory)))):
        await run(agent(ws, um), "make a cache", "s1")
    store = um._revert_store()
    [record] = await store.ops("s1")
    record.cwd = None  # Recorded before the directory was.
    await store.put_op(record)

    plan, result = await revert(um, [1])
    assert plan.operations[0].actions[0].detail == "given by the model; the directory it ran in was not recorded"
    [action] = result.operations[0].actions
    assert action.outcome == EffectOutcome.FAILED and "does not say which directory" in action.message
    assert result.status == RevertStatus.PARTIAL
    assert cache.trace() == [f"create {inventory.resolve()}"]
    assert cache.file(inventory).exists() and cache.file(ws).read_bytes() == ROOT_MARKER
