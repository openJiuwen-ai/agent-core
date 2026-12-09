# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""How a call is declared, and what of its declaration revert keeps (B_20261209_0208).

A failed call keeps no reverse command; a reverse command is one line and runs like its
call; PowerShell declares its calls like bash; outward commands are found where they
run; global package commands built from lists do not repeat what already happened.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path

import pytest

import openjiuwen.core.single_agent.ability_manager as ability_manager_module
import openjiuwen.harness.revert.dependencies as dependencies
import openjiuwen.harness.revert.manager as manager_module
from openjiuwen.harness.revert import EffectCategory, EffectOutcome, RevertStatus
from openjiuwen.harness.revert.dependencies import global_revert, resolve_global, sudo_managers
from openjiuwen.harness.revert.effects import (
    UNTRACKED_TOOLS,
    DeclarationTable,
    outward_reason,
    parse_args,
    reverse_command_problem,
)
from openjiuwen.harness.revert.manager import RevertManager, _summary
from openjiuwen.harness.revert.models import ActionKind, OperationRecord, RevertAction
from openjiuwen.harness.revert.reasons import (
    FAILED_CALL_COMMAND,
    GIT_PUSH,
    GLOBAL_IN_SANDBOX,
    NO_REVERT_COMMAND,
    NO_SIDE_EFFECT,
    REVERSE_NOT_ONE_LINE,
)
from tests.unit_tests.core.foundation.tool.mcp.test_tool_annotations import notes_server_config
from tests.unit_tests.fixtures.deep_agent_interrupts import run, scripted
from tests.unit_tests.harness.revert.support import (  # noqa: F401
    agent,
    bash,
    calls,
    manager,
    model,
    ops,
    revert,
    runner,
    script,
)
from tests.unit_tests.harness.revert.test_revert_effects import FAKE_NPM

posix = pytest.mark.skipif(os.name != "posix", reason="the shell commands and fakes are POSIX")


@pytest.mark.parametrize(("command", "outward"), [
    ("git commit -m push", False),
    ("git -C repo push origin main", True),
    ("sudo -u deploy git push", True),
    ("bash -c 'git push origin'", True),
    ("eval 'git push'", True),
    ("timeout 10 docker ps", True),
    ("env -u HOME kubectl get pods", True),
    ("curl -XPOST https://example.test", True),
    ("curl https://example.test", False),
    ("gh pr create --fill", True),
    ("gh pr view 1", False),
    ("gh api repos/o/r", False),
    ("gh api -X POST repos/o/r/issues", True),
    ("npm publish", True),
    ("npm install left-pad", False),
    ("rsync -a dist/ host:/srv/www", True),
    ("rsync -a dist/ backup/", False),
    ("Invoke-RestMethod -Uri https://example.test -Method Post", True),
    ("Invoke-WebRequest https://example.test", False),
])
def test_outward_commands_are_found_where_they_run(command, outward):
    assert bool(outward_reason(command)) is outward
    if command.startswith(("git -C", "sudo -u")):
        assert outward_reason(command) == GIT_PUSH


def test_a_shell_call_is_reverted_through_its_own_shell():
    table = DeclarationTable()
    for tool in ("bash", "powershell"):
        assert table.declared_per_call(tool)
        call = table.for_call(tool, {"command": "x", "side_effect": "reversible", "reverse_command": "y"})
        assert call.declaration.revert_tool == tool
    code = table.for_call("code", {"code": "x", "side_effect": "reversible", "reverse_command": "y"})
    assert code.declaration.revert_tool == "bash"


def test_an_undeclared_call_is_reverted_in_the_workspace_and_says_what_else_it_may_have_done():
    table = DeclarationTable()
    plain = table.for_call("bash", {"command": "make build"})
    assert plain.declaration.category == EffectCategory.NONE and plain.gap == NO_SIDE_EFFECT
    pushed = table.for_call("bash", {"command": "git push"})
    assert pushed.declaration.category == EffectCategory.IRREVERSIBLE and pushed.detail == GIT_PUSH
    declared = table.for_call("powershell", {"command": "git push", "side_effect": "none"})
    assert declared.declaration.category == EffectCategory.IRREVERSIBLE, "PowerShell commands are checked too"


def test_core_tools_that_only_read_or_plan_are_not_recorded():
    assert {"todo_write", "lsp", "skill_tool", "submit_goal_report", "consult_reference_models"} <= UNTRACKED_TOOLS


def test_tool_arguments_are_read_as_the_tool_runner_reads_them():
    assert parse_args('{"command": "ls", "side_effect": "none"') == {"command": "ls", "side_effect": "none"}
    assert parse_args("not json") == {}


@pytest.mark.parametrize(("value", "problem"), [
    ("docker rm -f db", None),
    ("  docker rm -f db  ", None),
    ("docker rm -f db\nrm -rf ~", REVERSE_NOT_ONE_LINE),
    ("", NO_REVERT_COMMAND),
    (["docker", "rm"], NO_REVERT_COMMAND),
])
def test_a_reverse_command_is_one_line(value, problem):
    assert reverse_command_problem(value) == problem


def test_a_package_installed_through_sudo_is_reverted_through_sudo():
    assert sudo_managers("sudo -E npm i -g a && npm i -g b && pip install c") == {"npm"}
    command, _ = global_revert("npm", {"b": "1.0.0"}, {"a": "2.0.0"}, sudo=True)
    assert command == "sudo -n npm uninstall -g a && sudo -n npm install -g b@1.0.0"


@posix
def test_pip_is_the_one_the_shell_finds_whatever_the_agent_runs_in(tmp_path, monkeypatch):
    ws, venv = tmp_path / "ws", tmp_path / "tools-venv"
    ws.mkdir()
    (venv / "pyvenv.cfg").parent.mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = /usr/bin\n")
    script(venv / "bin" / "pip", "#!/bin/sh\n")
    monkeypatch.setenv("PATH", f"{venv / 'bin'}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("VIRTUAL_ENV", str(venv))  # The agent's own environment does not decide.
    assert resolve_global("pip:pip", ws) == f"pip:{venv / 'bin' / 'pip'}"
    inside = ws / ".venv"
    (inside / "bin").mkdir(parents=True)
    (inside / "pyvenv.cfg").write_text("home = /usr/bin\n")
    script(inside / "bin" / "pip", "#!/bin/sh\n")
    monkeypatch.setenv("PATH", f"{inside / 'bin'}{os.pathsep}{os.environ['PATH']}")
    assert resolve_global("pip:pip", ws) is None, "the workspace environment is scanned instead"


def test_a_package_manager_is_started_by_its_full_path(monkeypatch):
    started = []

    def fake_run(argv, **_kwargs):
        started.append(argv)
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    monkeypatch.setattr(dependencies.shutil, "which", lambda name: f"C:/nodejs/{name}.CMD")
    monkeypatch.setattr(dependencies.subprocess, "run", fake_run)
    dependencies.list_global("npm")
    assert started[0][0] == "C:/nodejs/npm.CMD", "Windows starts a .cmd script only by its full path"


def test_a_code_call_is_shown_by_its_code():
    assert _summary("code", {"code": "print(1)", "side_effect": "none"}) == "print(1)"


@pytest.mark.asyncio
async def test_a_sandboxed_call_reads_no_package_list_of_this_machine(tmp_path, monkeypatch):
    um = RevertManager(storage_dir=tmp_path / "store")
    um.bind_workspace(tmp_path / "ws", sandboxed=True)
    monkeypatch.setattr(manager_module, "list_global", lambda _manager: pytest.fail("read on the host"))
    record = OperationRecord(session_id="s", op_id=1, round=1, tool_name="bash")
    before = await um._observe_before(record, args={"command": "npm i -g cowsay", "side_effect": "none"})
    assert not before.global_before and before.gaps == [GLOBAL_IN_SANDBOX.format(managers="npm")]


@pytest.mark.asyncio
async def test_a_revert_tool_that_never_answers_reads_as_unknown(tmp_path, monkeypatch):
    um = RevertManager(storage_dir=tmp_path / "store")

    async def never(_tool, _args):
        await asyncio.sleep(30)

    monkeypatch.setattr(um, "_invoke_tool", never)
    monkeypatch.setattr(manager_module, "_REVERT_TOOL_TIMEOUT_S", 0.05)
    record = OperationRecord(session_id="s", op_id=1, round=1, tool_name="cron_create_job",
                             revert_tool="cron_delete_job", revert_args={"job_id": "j"})
    action = RevertAction(action_id="1:1", op_id=1, kind=ActionKind.COMMAND, target="cron_delete_job")
    outcome, message = await um._run_command(record, action)
    assert outcome == EffectOutcome.UNKNOWN and "did not answer" in message


@posix
@pytest.mark.asyncio
async def test_a_failed_call_keeps_no_reverse_command(tmp_path, runner):
    ws, marker = tmp_path / "ws", tmp_path / "deleted-by-reverse-command"
    ws.mkdir()
    marker.write_text("someone else's")
    um = manager(tmp_path)
    with scripted(model(bash("printf half > made.txt; exit 3", "c1", side_effect="reversible",
                             reverse=f"rm {marker}"))):
        await run(agent(ws, um), "make it", "s1")
    [view] = (await ops(um)).values()
    assert view.revertible and FAILED_CALL_COMMAND in view.reason, "its workspace change can still be reverted"
    assert not any(line.startswith("run ") for line in view.revert)

    plan, result = await revert(um, [1])
    assert [a.kind for a in plan.operations[0].actions] == [ActionKind.DELETE]
    assert result.status == RevertStatus.PARTIAL and FAILED_CALL_COMMAND in plan.operations[0].blockers
    assert not (ws / "made.txt").exists() and marker.read_text() == "someone else's"


@posix
@pytest.mark.asyncio
async def test_an_undeclared_call_can_be_chosen_and_its_workspace_change_is_reverted(tmp_path, runner):
    ws = tmp_path / "ws"
    ws.mkdir()
    um = manager(tmp_path)
    with scripted(model(bash("printf x > notes.txt", "c1", side_effect=None))):
        await run(agent(ws, um), "write notes", "s1")
    [view] = (await ops(um)).values()
    assert view.revertible and NO_SIDE_EFFECT in view.reason

    plan, result = await revert(um, [1])
    assert NO_SIDE_EFFECT in plan.operations[0].blockers, "the plan says what else it may have done"
    assert result.status == RevertStatus.PARTIAL and not (ws / "notes.txt").exists()


@posix
@pytest.mark.asyncio
async def test_a_reverse_command_runs_like_its_call_and_only_on_one_line(tmp_path, runner):
    ws = tmp_path / "ws"
    ws.mkdir()
    um = manager(tmp_path)
    with scripted(model(
        bash("mkdir a", "c1", side_effect="reversible", reverse="  rmdir a  ", timeout=7),
        bash("mkdir b", "c2", side_effect="reversible", reverse="rmdir b\nrm -rf ~"),
    )):
        await run(agent(ws, um), "make dirs", "s1")
    records = {r.op_id: r for r in await um._revert_store().ops("s1")}
    assert records[1].revert_args == {"command": "rmdir a", "timeout": 7}
    assert records[2].revert_args is None and records[2].detail == REVERSE_NOT_ONE_LINE


@posix
@pytest.mark.asyncio
async def test_a_package_command_with_nothing_left_to_do_is_not_run(tmp_path, runner, monkeypatch):
    ws, global_dir, bin_dir = tmp_path / "ws", tmp_path / "global", tmp_path / "bin"
    ws.mkdir()
    global_dir.mkdir()
    script(bin_dir / "npm", FAKE_NPM)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_NPM_GLOBAL", str(global_dir))
    um = manager(tmp_path)
    with scripted(model(bash("npm install -g cowsay@1.6.0", "c1", side_effect="reversible",
                             reverse="npm uninstall -g cowsay"))):
        await run(agent(ws, um), "install globally", "s1")

    _, result = await revert(um, [1])
    model_given, from_lists = result.operations[0].actions
    assert model_given.outcome == from_lists.outcome == EffectOutcome.REVERTED
    assert from_lists.message.startswith("not run"), "the model's command already uninstalled it"
    assert result.status == RevertStatus.COMPLETED and not (global_dir / "cowsay").exists()


@pytest.mark.asyncio
async def test_mcp_tools_run_one_at_a_time_from_the_first_round(tmp_path, runner, monkeypatch):
    decisions = []
    original = ability_manager_module.AbilityManager._is_parallel_safe_tool_call

    def spy(tool_call, tool_cards=None):
        decision = original(tool_call, tool_cards)
        decisions.append((tool_call.name, decision))
        return decision

    monkeypatch.setattr(ability_manager_module.AbilityManager, "_is_parallel_safe_tool_call", staticmethod(spy))
    ws = tmp_path / "ws"
    ws.mkdir()
    um = manager(tmp_path)
    step = calls(("mcp_notes_write", {"key": "a", "value": "1"}, "c1"),
                 ("mcp_notes_write", {"key": "b", "value": "2"}, "c2"))
    with scripted(model(step)):
        await run(agent(ws, um, mcps=[notes_server_config(tmp_path)]), "take notes", "s1")
    writes = [decision for name, decision in decisions if name == "mcp_notes_write"]
    assert writes and not any(writes), "each write is scanned on its own"
    assert len(json.loads(json.dumps([v.op_id for v in (await ops(um)).values()]))) == 2
