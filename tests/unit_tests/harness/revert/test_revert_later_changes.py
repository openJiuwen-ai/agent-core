# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Changes someone made after the agent: the revert still puts everything back, and names what it overwrote.

- A directory the call created is deleted whole, with what someone added in it later.
- A file, a directory's permissions or an outside path someone changed again is written back.
- An environment the call created is deleted whole, with the packages someone installed in it later.
- The plan names each such change before the person confirms; the result and the model's note name it after.
- Only failed actions, cancelled actions and effects that cannot be reverted leave a revert partly done.
"""
from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.harness.revert import EffectOutcome, LaterChange, RevertApproval, RevertStatus
from openjiuwen.harness.revert.dependencies import list_packages
from openjiuwen.harness.revert.objects import ObjectStore
from openjiuwen.harness.revert.tool import render_plan
from openjiuwen.harness.revert.workspace import WorkspaceSnapshot
from tests.unit_tests.fixtures.deep_agent_interrupts import run, scripted
from tests.unit_tests.harness.revert.support import (  # noqa: F401
    agent,
    bash,
    manager,
    model,
    ops,
    rounds_of,
    runner,
    script,
    revert,
)
from tests.unit_tests.harness.revert.test_revert_effects import FAKE_PIP

pytestmark = pytest.mark.skipif(os.name != "posix", reason="the shell commands and fakes are POSIX")

MAKE_REPORT = "mkdir -p out && printf 'v1\\n' > out/report.md"


def _workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    return ws


def _overwrites(plan) -> dict[str, dict[str, LaterChange]]:
    """Each action's target with what it overwrites, for the actions that overwrite something."""
    return {a.target: a.overwrites for op in plan.operations for a in op.actions if a.overwrites}


def _notes_in(request) -> list[str]:
    texts = [str(m.get("content") if isinstance(m, dict) else getattr(m, "content", "")) for m in request]
    return [text for text in texts if text.startswith(("[撤销]", "[Revert]"))]


def _pip(venv: Path, *specs: str) -> None:
    subprocess.run([str(venv / "bin/python"), "-m", "pip", "install", *specs], check=True)


@pytest.mark.asyncio
async def test_a_created_directory_goes_whole_and_the_persons_changes_in_it_are_named(tmp_path, runner):
    ws = _workspace(tmp_path)
    um = manager(tmp_path)
    ag = agent(ws, um)
    llm = model()
    rounds_of(llm, [bash(MAKE_REPORT, "c1")], [])
    with scripted(llm):
        await run(ag, "write the report", "s1")
        (ws / "out/report.md").write_text("v1 plus my notes\n")
        (ws / "out/drafts").mkdir()
        (ws / "out/drafts/a.md").write_text("mine")
        (ws / "out/todo.md").write_text("mine too")
        plan, result = await revert(um, [1])
        await run(ag, "what is left?", "s1")

    assert _overwrites(plan) == {
        "out/report.md": {"out/report.md": LaterChange.CHANGED},
        "out": {"out/drafts": LaterChange.ADDED, "out/todo.md": LaterChange.ADDED},
    }, "an added directory is named once, not each file in it"
    assert plan.changed_after == ["out/drafts", "out/report.md", "out/todo.md"]
    assert ("撤销会覆盖或删除之后的人为改动：out/drafts（新加）、out/report.md（改过）、out/todo.md（新加）"
            in render_plan(plan, "cn"))
    assert ("This revert overwrites or deletes later changes by someone else: out/drafts (added), "
            "out/report.md (changed), out/todo.md (added)") in render_plan(plan, "en")

    assert not (ws / "out").exists(), "the directory the call created is deleted whole"
    [done] = result.operations
    assert done.reverted and not done.partial and result.status == RevertStatus.COMPLETED
    assert {a.outcome for a in done.actions} == {EffectOutcome.REVERTED}
    cn = result.note.startswith("[撤销]")
    named = ("覆盖或删除了之后的人为改动：out/drafts（新加）、out/report.md（改过）、out/todo.md（新加）" if cn
             else "overwrote or deleted later changes by someone else: out/drafts (added), "
                  "out/report.md (changed), out/todo.md (added)")
    assert named in result.note
    [note] = _notes_in(llm.call_history[-1])
    assert note == result.note, "the model is told the same"
    assert not (await ops(um))[MAKE_REPORT].reverted_partly


@pytest.mark.asyncio
async def test_a_change_inside_a_created_directory_after_the_plan_was_shown_refuses_it(tmp_path, runner):
    ws = _workspace(tmp_path)
    um = manager(tmp_path)
    with scripted(model(bash(MAKE_REPORT, "c1"))):
        await run(agent(ws, um), "write the report", "s1")
    plan = await um.plan_revert("s1", [1])
    assert plan.changed_after == []
    (ws / "out/todo.md").write_text("added while the confirmation was open")

    with pytest.raises(BaseError, match="changed since it was shown"):
        await um.apply_revert(RevertApproval(plan_id=plan.plan_id))
    assert (ws / "out/todo.md").exists(), "nothing ran"


@pytest.mark.asyncio
async def test_a_file_and_permissions_someone_changed_are_put_back_and_named(tmp_path, runner):
    ws = _workspace(tmp_path)
    (ws / "orders.csv").write_text("id\n")
    (ws / "archive").mkdir(mode=0o755)
    os.chmod(ws / "archive", 0o755)
    um = manager(tmp_path)
    with scripted(model(bash("printf 'id\\n1\\n' > orders.csv && chmod 0700 archive", "c1"))):
        await run(agent(ws, um), "add an order and lock the archive", "s1")
    (ws / "orders.csv").write_text("id\n1\n2\n")
    os.chmod(ws / "archive", 0o750)

    plan, result = await revert(um, [1])
    assert _overwrites(plan) == {"orders.csv": {"orders.csv": LaterChange.CHANGED},
                                 "archive": {"archive": LaterChange.CHANGED}}
    assert (ws / "orders.csv").read_text() == "id\n" and stat.S_IMODE((ws / "archive").lstat().st_mode) == 0o755
    assert result.status == RevertStatus.COMPLETED


@pytest.mark.asyncio
async def test_a_file_someone_deleted_is_written_back_and_one_the_call_created_is_not_named(tmp_path, runner):
    ws = _workspace(tmp_path)
    (ws / "orders.csv").write_text("id\n")
    um = manager(tmp_path)
    with scripted(model(bash("printf 'id\\n1\\n' > orders.csv && printf x > scratch.txt", "c1"))):
        await run(agent(ws, um), "edit", "s1")
    (ws / "orders.csv").unlink()
    (ws / "scratch.txt").unlink()

    plan, result = await revert(um, [1])
    assert _overwrites(plan) == {"orders.csv": {"orders.csv": LaterChange.REMOVED}}, \
        "a deleted file the revert would delete anyway overwrites nothing"
    assert (ws / "orders.csv").read_text() == "id\n" and result.status == RevertStatus.COMPLETED


@pytest.mark.asyncio
async def test_an_outside_path_someone_changed_is_put_back_and_named(tmp_path, runner):
    ws, home = _workspace(tmp_path), tmp_path / "home"
    home.mkdir()
    rc = home / ".toolrc"
    rc.write_text("theme=light\n")
    um = manager(tmp_path)
    with scripted(model(bash(f"echo plugin=on >> {rc}", "c1", external=[str(rc)]))):
        await run(agent(ws, um), "enable the plugin", "s1")
    rc.write_text("theme=light\nplugin=on\nmine=1\n")

    plan, result = await revert(um, [1])
    assert _overwrites(plan) == {str(rc): {str(rc): LaterChange.CHANGED}}
    assert rc.read_text() == "theme=light\n" and result.status == RevertStatus.COMPLETED


@pytest.mark.asyncio
async def test_a_created_environment_goes_whole_with_the_packages_someone_installed(tmp_path, runner):
    ws = _workspace(tmp_path)
    um = manager(tmp_path)
    site = ".venv/lib/python3.11/site-packages"
    make = (f"mkdir -p {site}/x-1.0.dist-info && touch .venv/pyvenv.cfg "
            f"&& printf 'Name: x\\nVersion: 1.0\\n' > {site}/x-1.0.dist-info/METADATA")
    with scripted(model(bash(make, "c1"))):
        await run(agent(ws, um), "make a venv", "s1")
    (ws / f"{site}/y-2.0.dist-info").mkdir()
    (ws / f"{site}/y-2.0.dist-info/METADATA").write_text("Name: y\nVersion: 2.0\n")

    plan, result = await revert(um, [1])
    assert _overwrites(plan) == {".venv": {".venv::y": LaterChange.ADDED}}
    assert "撤销会覆盖或删除之后的人为改动：.venv::y（新加）" in render_plan(plan, "cn")
    assert not (ws / ".venv").exists() and result.status == RevertStatus.COMPLETED


@pytest.mark.asyncio
async def test_a_package_put_back_by_list_names_only_what_it_overwrites(tmp_path, runner):
    ws = _workspace(tmp_path)
    venv = ws / ".venv"
    (venv / "lib/python3.11/site-packages").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = /usr/bin\n")
    script(venv / "bin/python", FAKE_PIP)
    _pip(venv, "foo==1.0")
    um = manager(tmp_path)
    with scripted(model(bash(".venv/bin/python -m pip install foo==1.1", "c1"))):
        await run(agent(ws, um), "upgrade foo", "s1")
    _pip(venv, "foo==1.2", "bar==2.0")  # The person upgrades foo again and adds bar.

    plan, result = await revert(um, [1])
    assert _overwrites(plan) == {".venv": {".venv::foo": LaterChange.CHANGED}}, "bar is not touched, so not named"
    assert list_packages(venv) == {"foo": "1.0", "bar": "2.0"} and result.status == RevertStatus.COMPLETED


@pytest.mark.asyncio
async def test_an_environment_made_inside_a_created_directory_is_taken_along(tmp_path, runner):
    ws = _workspace(tmp_path)
    um = manager(tmp_path)
    site = "app/.venv/lib/python3.11/site-packages"
    llm = model()
    rounds_of(llm, [bash("mkdir -p app && printf 'print(1)\\n' > app/main.py", "c1")],
              [bash(f"mkdir -p {site} && touch app/.venv/pyvenv.cfg", "c2")])
    with scripted(llm):
        await run(agent(ws, um), "make the app", "s1")
        await run(agent(ws, um), "make its venv", "s1")
    (ws / "app/node_modules/left-pad").mkdir(parents=True)  # The person installs something of their own.

    plan, result = await revert(um, [1])
    assert [(op.op_id, op.pulled_in, op.shared) for op in plan.operations] == [(2, True, ["app/.venv"]),
                                                                                 (1, False, [])]
    assert _overwrites(plan) == {"app": {"app/node_modules": LaterChange.ADDED}}
    assert not (ws / "app").exists() and result.status == RevertStatus.COMPLETED
    listed = await ops(um)
    assert all(view.reverted_by is not None for view in listed.values() if not view.revert_of)


@pytest.mark.asyncio
async def test_a_cancelled_reverse_command_leaves_the_revert_partly_done(tmp_path, runner):
    ws, outside = _workspace(tmp_path), tmp_path / "outside"
    cache = outside / "cache"
    um = manager(tmp_path)
    with scripted(model(bash(f"mkdir -p {cache} && printf x > made.txt", "c1", side_effect="reversible",
                             reverse=f"rm -r {cache}"))):
        await run(agent(ws, um), "make a cache", "s1")
    plan = await um.plan_revert("s1", [1])
    [command] = [a for a in plan.operations[0].actions if a.kind.value == "command"]

    result = await um.apply_revert(RevertApproval(plan_id=plan.plan_id, cancelled_actions=[command.action_id]))
    outcomes = {a.kind.value: a.outcome for a in result.operations[0].actions}
    assert outcomes == {"command": EffectOutcome.CANCELLED, "delete": EffectOutcome.REVERTED}
    assert cache.is_dir() and not (ws / "made.txt").exists()
    assert result.status == RevertStatus.PARTIAL and not result.operations[0].reverted


def test_an_approval_no_longer_takes_paths_to_overwrite():
    with pytest.raises(ValueError, match="include_changed"):
        RevertApproval(plan_id="p1", include_changed=["data/a.csv"])


def test_deleting_a_directory_spares_a_kept_directory_inside(tmp_path):
    root = tmp_path / "ws"
    (root / ".agent/memory").mkdir(parents=True)
    (root / ".agent/memory/m.md").write_text("remember")
    (root / ".agent/notes/n.md").parent.mkdir()
    (root / ".agent/notes/n.md").write_text("x")
    snapshot = WorkspaceSnapshot(root, ObjectStore(tmp_path / "objects", size_cap=None),
                                 kept_dirs=frozenset({".agent/memory"}))

    report = snapshot.apply({".agent": None})
    assert (root / ".agent/memory/m.md").read_text() == "remember", "the agent's memory is never reverted"
    assert not (root / ".agent/notes").exists() and report.deleted == [".agent"] and not report.failed
