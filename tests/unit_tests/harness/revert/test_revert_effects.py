# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Effects beyond workspace files: reverse commands, failures, outside paths, processes, packages (V-10, V-11, V-14).

Package managers are faked without the network: a virtual environment's
``bin/python`` is a shell script that implements ``-m pip install`` /
``uninstall`` by writing ``*.dist-info`` directories; ``npm`` on PATH does the same
for ``node_modules`` and for a directory standing in for the global packages.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from openjiuwen.harness.revert import ActionKind, EffectOutcome, RevertApproval, RevertStatus
from openjiuwen.harness.revert.dependencies import list_packages, restore_packages
import openjiuwen.harness.revert.manager as manager_module
from openjiuwen.harness.revert.reasons import NO_PROCESS_HANDLE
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

pytestmark = pytest.mark.skipif(os.name != "posix", reason="the shell commands and fakes are POSIX")

FAKE_PIP = r"""#!/bin/sh
SP="$(cd "$(dirname "$0")/.." && pwd)/lib/python3.11/site-packages"
[ "$1" = "-m" ] && [ "$2" = "pip" ] || exit 1
shift 2
case "$1" in
  --version) echo "pip 0 (fake)"; exit 0 ;;
  uninstall) shift
    for a in "$@"; do [ "$a" = "-y" ] && continue; rm -rf "$SP/$a"-*.dist-info; done; exit 0 ;;
  install) shift
    for spec in "$@"; do
      name="${spec%%==*}"; ver="${spec##*==}"
      rm -rf "$SP/$name"-*.dist-info; d="$SP/$name-$ver.dist-info"; mkdir -p "$d"
      printf 'Metadata-Version: 2.1\nName: %s\nVersion: %s\n' "$name" "$ver" > "$d/METADATA"
    done; exit 0 ;;
esac
exit 1
"""

FAKE_NPM = r"""#!/bin/sh
G="$FAKE_NPM_GLOBAL"
cmd="$1"; shift
global=0
case "$cmd" in
  ls)
    printf '{"dependencies":{'; first=1
    for f in "$G"/*; do [ -f "$f" ] || continue
      [ $first = 1 ] || printf ','; printf '"%s":{"version":"%s"}' "$(basename "$f")" "$(cat "$f")"; first=0
    done; printf '}}\n'; exit 0 ;;
  install|i)
    for a in "$@"; do case "$a" in -g|--global) global=1 ;; esac; done
    for s in "$@"; do case "$s" in -*) continue ;; esac
      n="${s%@*}"; v="${s##*@}"; [ "$n" = "$s" ] && v="1.0.0"
      if [ $global = 1 ]; then echo "$v" > "$G/$n"
      else mkdir -p "node_modules/$n"; printf '{"name":"%s","version":"%s"}' "$n" "$v" > "node_modules/$n/package.json"; fi
    done; [ $global = 1 ] || printf '{"packages":{}}' > node_modules/.package-lock.json; exit 0 ;;
  uninstall|remove|rm)
    for a in "$@"; do case "$a" in -g|--global) global=1 ;; esac; done
    for a in "$@"; do case "$a" in -*) continue ;; esac
      if [ $global = 1 ]; then rm -f "$G/$a"; else rm -rf "node_modules/$a"; fi
    done; [ $global = 1 ] || printf '{"packages":{}}' > node_modules/.package-lock.json; exit 0 ;;
esac
exit 1
"""


def _venv(ws: Path, packages: dict[str, str]) -> Path:
    venv = ws / ".venv"
    (venv / "lib/python3.11/site-packages").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = /usr/bin\n")
    python = script(venv / "bin/python", FAKE_PIP)
    if packages:
        subprocess.run([str(python), "-m", "pip", "install", *(f"{n}=={v}" for n, v in packages.items())], check=True)
    return python


@pytest.mark.asyncio
async def test_a_reverse_command_runs_when_its_call_is_reverted(tmp_path, runner):
    ws, outside = tmp_path / "ws", tmp_path / "outside"
    ws.mkdir()
    cache = outside / "cache"
    um = manager(tmp_path)
    with scripted(model(bash(f"mkdir -p {cache}", "c1", side_effect="reversible", reverse=f"rm -r {cache}"))):
        await run(agent(ws, um), "make a cache", "s1")
    assert cache.is_dir()
    [view] = (await ops(um)).values()
    assert view.revertible and view.revert == [f"run rm -r {cache}"]

    _, result = await revert(um, [1])
    assert result.status == RevertStatus.COMPLETED and not cache.exists()


@pytest.mark.asyncio
async def test_a_reverse_command_the_shell_checks_refuse_is_not_run(tmp_path, runner):
    ws = tmp_path / "ws"
    ws.mkdir()
    um = manager(tmp_path)
    with scripted(model(bash("mkdir -p cache", "c1", side_effect="reversible", reverse="rm -r $(pwd)/cache"))):
        await run(agent(ws, um), "make a cache", "s1")
    (ws / "cache" / "keep.txt").write_text("mine")  # Made after the agent, so the directory is not deleted.

    _, result = await revert(um, [1])
    [command] = [a for a in result.operations[0].actions if a.kind.value == "command"]
    assert command.outcome == EffectOutcome.FAILED and "blocked" in command.message
    assert result.status == RevertStatus.PARTIAL


@pytest.mark.asyncio
async def test_a_failed_revert_skips_older_operations_on_the_same_object_and_continues(tmp_path, runner):
    ws = tmp_path / "ws"
    ws.mkdir()
    um = manager(tmp_path, file_size_cap=4, use_clones=False)
    llm = model(
        bash("printf one-too-long > f.txt", "c1"),  # Over the cap: #2 cannot write it back.
        bash("printf two > f.txt", "c2"),
        bash("printf x > g.txt", "c3"),
    )
    with scripted(llm):
        await run(agent(ws, um), "go", "s1")

    plan, result = await revert(um, [1, 3])
    assert [op.op_id for op in plan.operations] == [3, 2, 1]
    by_id = {op.op_id: op for op in result.operations}
    assert by_id[3].reverted and not (ws / "g.txt").exists(), "an operation on another object is still reverted"
    assert not by_id[2].reverted and any(a.outcome == EffectOutcome.FAILED for a in by_id[2].actions)
    assert all(a.outcome == EffectOutcome.SKIPPED for a in by_id[1].actions)
    assert (ws / "f.txt").read_text() == "two", "#1 was skipped, so f.txt stays as #2 found it"
    assert result.status == RevertStatus.PARTIAL
    assert "#1" in result.note and "#2" in result.note


@pytest.mark.asyncio
async def test_a_failed_command_holds_back_only_what_it_should_have_put_back(tmp_path, runner):
    ws = tmp_path / "ws"
    ws.mkdir()
    um = manager(tmp_path)
    with scripted(model(
        bash("printf one > f.txt", "c1"),
        bash("printf two > f.txt", "c2", side_effect="reversible", reverse="exit 3"),
    )):
        await run(agent(ws, um), "go", "s1")

    _, result = await revert(um, [1])
    first, second = sorted(result.operations, key=lambda op: op.op_id)
    assert [a.outcome for a in second.actions] == [EffectOutcome.FAILED, EffectOutcome.REVERTED]
    assert first.reverted and not (ws / "f.txt").exists(), "#2 put f.txt back, so #1 is reverted too"
    assert not second.reverted and result.status == RevertStatus.PARTIAL

    plan, _ = await revert(um, [2])
    assert [a.kind for a in plan.operations[0].actions] == [ActionKind.COMMAND], "only its command is left"


@pytest.mark.asyncio
async def test_a_declared_outside_path_is_put_back(tmp_path, runner):
    ws, home = tmp_path / "ws", tmp_path / "home"
    ws.mkdir()
    home.mkdir()
    rc = home / ".toolrc"
    rc.write_text("theme=light\n")
    um = manager(tmp_path)
    with scripted(model(bash(f"echo plugin=on >> {rc}", "c1", external=[str(rc)]))):
        await run(agent(ws, um), "enable the plugin", "s1")
    assert rc.read_text() == "theme=light\nplugin=on\n"
    [view] = (await ops(um)).values()
    assert view.revertible and view.revert == [f"put back {rc}"]

    _, result = await revert(um, [1])
    assert result.status == RevertStatus.COMPLETED and rc.read_text() == "theme=light\n"


@pytest.mark.asyncio
async def test_a_background_process_is_stopped(tmp_path, runner):
    ws = tmp_path / "ws"
    ws.mkdir()
    um = manager(tmp_path)
    with scripted(model(bash("sleep 60", "c1", run_in_background=True))):
        await run(agent(ws, um), "serve", "s1")
    [record] = await um._revert_store().ops("s1")
    assert record.pid is not None
    os.kill(record.pid, 0)  # Running.

    _, result = await revert(um, [1])
    assert result.status == RevertStatus.COMPLETED
    assert result.operations[0].actions[0].message == "stopped"
    with pytest.raises(ProcessLookupError):
        os.kill(record.pid, 0)


@pytest.mark.asyncio
async def test_a_background_process_without_a_usable_handle_stays_and_says_why(tmp_path, runner, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    um = manager(tmp_path)
    monkeypatch.setattr(manager_module.SHELL_PROCESS_REGISTRY, "receipt_available", lambda _receipt: False)
    with scripted(model(bash("sleep 2", "c1", run_in_background=True))):
        await run(agent(ws, um), "serve", "s1")
    [record] = await um._revert_store().ops("s1")
    assert record.pid is None and NO_PROCESS_HANDLE in record.generated_cannot


@pytest.mark.asyncio
async def test_a_package_install_in_the_workspace_environment_is_reverted(tmp_path, runner):
    ws = tmp_path / "ws"
    ws.mkdir()
    _venv(ws, {"foo": "1.0"})
    um = manager(tmp_path)
    with scripted(model(bash(".venv/bin/python -m pip install bar==2.0 foo==1.1", "c1"))):
        await run(agent(ws, um), "install", "s1")
    assert list_packages(ws / ".venv") == {"bar": "2.0", "foo": "1.1"}
    [view] = (await ops(um)).values()
    assert view.files == [] and view.revert == ["restore the packages of .venv: uninstall bar 2.0, foo 1.1 → 1.0"]

    _, result = await revert(um, [1])
    assert result.status == RevertStatus.COMPLETED and list_packages(ws / ".venv") == {"foo": "1.0"}


@pytest.mark.asyncio
async def test_reverting_an_upgrade_leaves_a_later_independent_install(tmp_path, runner):
    ws = tmp_path / "ws"
    ws.mkdir()
    _venv(ws, {"foo": "1.0"})
    um = manager(tmp_path)
    pip = ".venv/bin/python -m pip install"
    steps = [
        [bash("printf 'id\\n1\\n' > 订单.csv", "c1")],
        [bash(f"{pip} foo==1.1", "c2")],
        [bash("printf '2\\n' >> 订单.csv && printf 'sku\\n' > 备货单.csv", "c3")],
        [bash(f"{pip} bar==2.0", "c4")],
        [bash("printf 'a\\n' >> 备货单.csv", "c5")],
    ]
    llm = model()
    rounds_of(llm, *steps)
    ag = agent(ws, um)
    with scripted(llm):
        for number in range(1, 6):
            await run(ag, f"step {number}", "s1")
    assert list_packages(ws / ".venv") == {"bar": "2.0", "foo": "1.1"}

    files_first = await um.plan_revert("s1", [1])
    assert [op.op_id for op in files_first.operations] == [5, 3, 1], "the file rule still takes later edits along"
    await um.decline_revert(files_first.plan_id)

    plan = await um.plan_revert("s1", [2])
    assert [op.op_id for op in plan.operations] == [2], "the later install of bar is not taken along"
    [action] = plan.operations[0].actions
    assert (action.target, action.detail) == (".venv", "foo 1.1 → 1.0"), "the plan names what it puts back"
    result = await um.apply_revert(RevertApproval(plan_id=plan.plan_id))
    assert result.status == RevertStatus.COMPLETED
    assert list_packages(ws / ".venv") == {"bar": "2.0", "foo": "1.0"}, "only what #2 changed is put back"
    assert "foo 1.1 → 1.0" in result.note and "bar" not in result.note, "the model is told which packages went back"
    by_id = {view.op_id: view for round_view in await um.list_rounds("s1") for view in round_view.operations}
    assert by_id[2].reverted_by is not None and by_id[4].reverted_by is None and by_id[4].revertible

    _, result = await revert(um, [4])
    assert result.status == RevertStatus.COMPLETED and list_packages(ws / ".venv") == {"foo": "1.0"}


@pytest.mark.asyncio
async def test_reverting_an_npm_upgrade_leaves_a_later_independent_install(tmp_path, runner, monkeypatch):
    ws, bin_dir = tmp_path / "ws", tmp_path / "bin"
    (ws / "node_modules/left-pad").mkdir(parents=True)
    (ws / "package.json").write_text('{"name": "shop"}')
    (ws / "node_modules/left-pad/package.json").write_text('{"name": "left-pad", "version": "1.0.0"}')
    script(bin_dir / "npm", FAKE_NPM)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    um = manager(tmp_path)
    llm = model()
    rounds_of(llm, [bash("npm install --no-save left-pad@1.1.0", "c1")],
              [bash("npm install --no-save is-odd@3.0.0", "c2")])
    ag = agent(ws, um)
    with scripted(llm):
        await run(ag, "upgrade", "s1")
        await run(ag, "add", "s1")

    plan = await um.plan_revert("s1", [1])
    assert [op.op_id for op in plan.operations] == [1]
    assert [a.detail for a in plan.operations[0].actions] == ["left-pad 1.1.0 → 1.0.0"]
    _, result = await revert(um, [1])
    assert result.status == RevertStatus.COMPLETED
    assert list_packages(ws / "node_modules") == {"is-odd": "3.0.0", "left-pad": "1.0.0"}


def test_a_package_manager_that_claims_success_without_the_change_is_caught(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    _venv(ws, {"foo": "1.1", "bar": "2.0"})
    script(ws / ".venv/bin/python", "#!/bin/sh\nexit 0\n")  # Answers every pip command with success, changes nothing.
    error = restore_packages(ws, ".venv", {"foo": "1.0", "baz": None})
    assert error is not None and "install foo==1.0" in error, "success is checked against the environment"
    assert restore_packages(ws, ".venv", {"bar": "2.0"}) is None, "a package already as it was needs no command"


@pytest.mark.asyncio
async def test_an_environment_the_call_created_is_deleted(tmp_path, runner):
    ws = tmp_path / "ws"
    ws.mkdir()
    um = manager(tmp_path)
    make = (f"mkdir -p .venv/lib/python3.11/site-packages/x-1.0.dist-info && touch .venv/pyvenv.cfg "
            f"&& printf 'Name: x\\nVersion: 1.0\\n' > .venv/lib/python3.11/site-packages/x-1.0.dist-info/METADATA")
    with scripted(model(bash(make, "c1"))):
        await run(agent(ws, um), "make a venv", "s1")
    [view] = (await ops(um)).values()
    assert view.revert == ["delete the environment .venv"]
    _, result = await revert(um, [1])
    assert result.status == RevertStatus.COMPLETED and not (ws / ".venv").exists()


@pytest.mark.asyncio
async def test_a_global_install_is_reverted(tmp_path, runner, monkeypatch):
    ws, global_dir, bin_dir = tmp_path / "ws", tmp_path / "global", tmp_path / "bin"
    ws.mkdir()
    global_dir.mkdir()
    (global_dir / "typescript").write_text("5.0.0")
    script(bin_dir / "npm", FAKE_NPM)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_NPM_GLOBAL", str(global_dir))
    um = manager(tmp_path)
    with scripted(model(bash("npm install -g cowsay@1.6.0 typescript@5.4.0", "c1"))):
        await run(agent(ws, um), "install globally", "s1")
    assert (global_dir / "cowsay").exists()
    [view] = (await ops(um)).values()
    assert view.revertible and any("npm uninstall -g cowsay" in line for line in view.revert)

    _, result = await revert(um, [1])
    assert result.status == RevertStatus.COMPLETED
    assert not (global_dir / "cowsay").exists() and (global_dir / "typescript").read_text().strip() == "5.0.0"


@pytest.mark.asyncio
async def test_revert_selects_node_manager_after_its_own_lockfile_restore(tmp_path, runner, monkeypatch):
    ws, bin_dir = tmp_path / "ws", tmp_path / "bin"
    (ws / "node_modules/left-pad").mkdir(parents=True)
    (ws / "package.json").write_text('{"name":"shop"}')
    (ws / "node_modules/left-pad/package.json").write_text('{"name":"left-pad","version":"1.0.0"}')
    script(bin_dir / "npm", FAKE_NPM)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    um = manager(tmp_path)
    with scripted(model(bash("npm install --no-save left-pad@1.1.0 && touch pnpm-lock.yaml", "c1"))):
        await run(agent(ws, um), "upgrade and change lockfile", "s1")
    plan, result = await revert(um, [1])
    assert [a.environment_manager for a in plan.operations[0].actions if a.kind.value == "restore_env"] == ["npm"]
    assert result.status == RevertStatus.COMPLETED and not (ws / "pnpm-lock.yaml").exists()
    assert list_packages(ws / "node_modules") == {"left-pad": "1.0.0"}
