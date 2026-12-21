# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Global package installs: one list per package manager, before and after the call.

- A command that installs with several managers is reverted for each of them.
- When a list cannot be read before or after the call, the operation stays listed with
  the manager and the phase; nothing is guessed for that manager, and what the other
  managers changed is still reverted, with the rest reported as left in place.

``npm`` and ``brew`` on PATH are fakes that keep their global packages in a directory.
"""
from __future__ import annotations

import os

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.harness.revert import ActionKind, RevertStatus
from openjiuwen.harness.revert import manager as manager_module
from openjiuwen.harness.revert.dependencies import global_managers, resolve_global
from openjiuwen.harness.revert.tool import render_plan, render_rounds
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
from tests.unit_tests.harness.revert.test_revert_effects import FAKE_NPM

pytestmark = pytest.mark.skipif(os.name != "posix", reason="the shell commands and fakes are POSIX")

FAKE_BREW = r"""#!/bin/sh
C="$FAKE_BREW_CELLAR"
cmd="$1"; shift
case "$cmd" in
  list) for f in "$C"/*; do [ -f "$f" ] || continue; echo "$(basename "$f") $(cat "$f")"; done; exit 0 ;;
  install) for n in "$@"; do echo "1.0" > "$C/$n"; done; exit 0 ;;
  uninstall) for n in "$@"; do rm -f "$C/$n"; done; exit 0 ;;
esac
exit 1
"""

NPM_FIRST = "npm install -g cowsay@1.6.0 && brew install wget"
BREW_FIRST = "brew install wget && npm install -g cowsay@1.6.0"


@pytest.fixture
def managers(tmp_path, monkeypatch):
    """The fakes' global package directories, each with a package installed before the session."""
    npm_global, cellar, bin_dir = tmp_path / "npm-global", tmp_path / "cellar", tmp_path / "bin"
    npm_global.mkdir()
    cellar.mkdir()
    (npm_global / "typescript").write_text("5.0.0\n")
    (cellar / "jq").write_text("1.7\n")
    script(bin_dir / "npm", FAKE_NPM)
    script(bin_dir / "brew", FAKE_BREW)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_NPM_GLOBAL", str(npm_global))
    monkeypatch.setenv("FAKE_BREW_CELLAR", str(cellar))
    return {"npm": npm_global, "brew": cellar}


def _fail_list(monkeypatch, manager: str, when: str) -> list[str]:
    """Make ``manager``'s list unreadable before or after the call; returns the lists read."""
    real, seen = manager_module.list_global, []

    def listing(name):
        seen.append(name)
        nth = seen.count(name)
        return None if name == manager and nth == (1 if when == "before" else 2) else real(name)

    monkeypatch.setattr(manager_module, "list_global", listing)
    return seen


def _gap(manager: str, when: str) -> str:
    return (f"the {manager} global package list could not be read {when} the call, so what the call installed, "
            f"removed or changed with {manager} is unknown and is not reverted")


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["before", "after"])
async def test_an_install_whose_list_cannot_be_read_stays_listed_with_its_reason(
        tmp_path, runner, monkeypatch, managers, when):
    ws = tmp_path / "ws"
    ws.mkdir()
    seen = _fail_list(monkeypatch, "npm", when)
    um = manager(tmp_path)
    with scripted(model(bash("npm install -g cowsay@1.6.0", "c1"))):
        await run(agent(ws, um), "install globally", "s1")
    assert seen == ["npm", "npm"]
    assert (managers["npm"] / "cowsay").read_text().strip() == "1.6.0", "the install itself succeeded"

    [view] = (await ops(um)).values()
    assert view.op_id == 1 and not view.revertible and view.reason == _gap("npm", when)
    assert f"#1 bash: npm install -g cowsay@1.6.0 — cannot be reverted: {_gap('npm', when)}" in render_rounds(
        await um.list_rounds("s1")), "the model's list has it too"
    [record] = await um._revert_store().ops("s1")
    assert record.generated_revert == [], "no uninstall is guessed"
    with pytest.raises(BaseError) as refused:
        await um.plan_revert("s1", [1])
    assert "#1 cannot be reverted" in str(refused.value) and _gap("npm", when) in str(refused.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("command", [NPM_FIRST, BREW_FIRST])
async def test_one_command_installing_with_two_managers_is_reverted_for_both(
        tmp_path, runner, managers, command):
    ws = tmp_path / "ws"
    ws.mkdir()
    um = manager(tmp_path)
    with scripted(model(bash(command, "c1"))):
        await run(agent(ws, um), "install globally", "s1")
    assert (managers["npm"] / "cowsay").exists() and (managers["brew"] / "wget").exists()

    [view] = (await ops(um)).values()
    assert view.revertible and view.reason == ""
    plan, result = await revert(um, [1])
    targets = [a.target for a in plan.operations[0].actions if a.kind == ActionKind.COMMAND]
    expected = ["npm uninstall -g cowsay", "brew uninstall wget"]
    assert targets == (expected if command == NPM_FIRST else expected[::-1]), "one action per manager, in order"
    assert not plan.operations[0].blockers
    assert result.status == RevertStatus.COMPLETED
    assert sorted(p.name for p in managers["npm"].iterdir()) == ["typescript"]
    assert sorted(p.name for p in managers["brew"].iterdir()) == ["jq"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failing, kept", [("brew", "npm"), ("npm", "brew")])
async def test_when_one_list_fails_the_other_manager_is_reverted_and_the_rest_is_reported(
        tmp_path, runner, monkeypatch, managers, failing, kept):
    ws = tmp_path / "ws"
    ws.mkdir()
    _fail_list(monkeypatch, failing, "after")
    um = manager(tmp_path)
    with scripted(model(bash(NPM_FIRST, "c1"))):
        await run(agent(ws, um), "install globally", "s1")

    [view] = (await ops(um)).values()
    assert view.revertible and view.reason == _gap(failing, "after"), "listed with what stays"
    assert f"— stays after the revert: {_gap(failing, 'after')}" in render_rounds(await um.list_rounds("s1"))
    plan, result = await revert(um, [1])
    assert f"  ! cannot revert: {_gap(failing, 'after')}" in render_plan(plan)
    [action] = plan.operations[0].actions
    assert action.target == {"npm": "npm uninstall -g cowsay", "brew": "brew uninstall wget"}[kept]
    assert plan.operations[0].blockers == [_gap(failing, "after")]
    assert result.status == RevertStatus.PARTIAL
    assert f"未能撤销或核实：调用后无法读取 {failing} 的全局包清单" in result.note
    left = {"npm": managers["npm"] / "cowsay", "brew": managers["brew"] / "wget"}
    assert not left[kept].exists() and left[failing].exists(), "the failing manager's install is still there"


def test_each_global_manager_of_a_command_is_found_once_in_order(tmp_path, monkeypatch):
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = /usr/bin\n")
    (venv / "bin" / "pip").write_text("#!/bin/sh\n")
    (venv / "bin" / "pip").chmod(0o755)
    assert global_managers(BREW_FIRST + " && npm i -g left-pad && pip install six") == ["brew", "npm", "pip:pip"]
    assert global_managers("npm install -g a; npm uninstall -g b") == ["npm"]
    assert global_managers(".venv/bin/python -m pip install six") == [], "a relative interpreter is not global"
    assert global_managers(f"{venv}/bin/pip install six") == [f"pip:{venv}/bin/pip"]
    assert resolve_global(f"pip:{venv}/bin/pip", tmp_path) is None, "a virtual environment in the workspace is scanned"
    assert global_managers("/usr/bin/python3 -m pip install six") == ["pip:/usr/bin/python3 -m pip"]
