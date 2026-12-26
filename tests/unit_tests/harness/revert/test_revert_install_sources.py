# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Reinstalling an old version looks where the call installed from (B_20261209_0940_revert-install-sources).

A call that installed with ``--no-index --find-links ./wheels`` had its packages from
that directory only; reinstalling the old version without those options asks an index
that may not have it. The options are kept with the call, a local directory made
absolute, and passed again.

They are kept by where each install went, so two environments of one command each get their own,
and pip's own options before ``install`` do not hide them (B_20261209_1037_revert-pip-sources-by-target).
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from openjiuwen.harness.revert import RevertStatus
from openjiuwen.harness.revert.dependencies import (
    env_sources,
    global_managers,
    global_revert,
    global_sources,
    list_packages,
    pip_sources,
)
from tests.unit_tests.fixtures.deep_agent_interrupts import run, scripted
from tests.unit_tests.harness.revert.support import (  # noqa: F401
    agent,
    bash,
    manager,
    model,
    rounds_of,
    runner,
    script,
    revert,
)

posix = pytest.mark.skipif(os.name != "posix", reason="the shell commands and fakes are POSIX")

OFFLINE_PIP = r"""#!/bin/sh
# pip without an index: a package installs only from a --find-links directory holding its wheel.
SP="$(cd "$(dirname "$0")/.." && pwd)/lib/python3.11/site-packages"
[ "$1" = "-m" ] && [ "$2" = "pip" ] || exit 1
shift 2
case "$1" in
  --version) echo "pip 0 (fake)"; exit 0 ;;
  uninstall) shift
    for a in "$@"; do [ "$a" = "-y" ] && continue; rm -rf "$SP/$a"-*.dist-info; done; exit 0 ;;
  install) shift
    links=""; specs=""
    while [ $# -gt 0 ]; do
      case "$1" in
        --no-index) shift ;;
        -f|--find-links) links="$2"; shift 2 ;;
        *) specs="$specs $1"; shift ;;
      esac
    done
    for spec in $specs; do
      if [ -z "$links" ] || [ ! -f "$links/${spec%%==*}-${spec##*==}-py3-none-any.whl" ]; then
        echo "ERROR: Could not find a version that satisfies the requirement $spec (from versions: none)" >&2
        exit 1
      fi
    done
    for spec in $specs; do
      name="${spec%%==*}"; ver="${spec##*==}"
      rm -rf "$SP/$name"-*.dist-info; d="$SP/$name-$ver.dist-info"; mkdir -p "$d"
      printf 'Metadata-Version: 2.1\nName: %s\nVersion: %s\n' "$name" "$ver" > "$d/METADATA"
    done; exit 0 ;;
esac
exit 1
"""


def test_the_source_options_of_a_pip_install_are_kept(tmp_path):
    ws = tmp_path / "ws"
    command = ".venv/bin/python -m pip install --no-index --find-links ./wheels foo==1.1"
    assert pip_sources(command, ws) == {str(ws / ".venv/bin/python"): ["--no-index", "--find-links", str(ws / "wheels")]}


@pytest.mark.parametrize("command, target, expected", [
    ("pip install -f wheels --index-url=https://mirror/simple -ihttps://other/simple foo", "pip",
     ["--find-links", "{ws}/wheels", "--index-url", "https://mirror/simple", "--index-url", "https://other/simple"]),
    ("cd env && pip3 install --find-links=../wheels foo", "pip3", ["--find-links", "{ws}/wheels"]),
    ("uv pip install -f/opt/wheels --extra-index-url https://x/simple --trusted-host x foo", "uv",
     ["--find-links", "/opt/wheels", "--extra-index-url", "https://x/simple", "--trusted-host", "x"]),
    ("pip install --no-index -f w a && pip install --no-index -f w b", "pip", ["--no-index", "--find-links", "{ws}/w"]),
    ("pip download -f wheels foo && pip install foo", "pip", []),
    ("pip install --find-links https://host/links/ foo", "pip", ["--find-links", "https://host/links/"]),
    # pip's, python's and uv's own options before the command word.
    ("pip -q install --no-index -f wheels foo", "pip", ["--no-index", "--find-links", "{ws}/wheels"]),
    ("pip --cache-dir /c --trusted-host x install foo", "pip", ["--trusted-host", "x"]),
    ("python3 -I -X utf8 -m pip --disable-pip-version-check install -f wheels foo", "python3",
     ["--find-links", "{ws}/wheels"]),
    ("uv -q pip install --python .venv/bin/python -f wheels foo", "{ws}/.venv/bin/python",
     ["--find-links", "{ws}/wheels"]),
    ("pip --python /opt/env/bin/python install -i https://m/simple foo", "/opt/env/bin/python",
     ["--index-url", "https://m/simple"]),
])
def test_source_options_are_read_as_pip_reads_them(tmp_path, command, target, expected):
    ws = tmp_path / "ws"
    assert pip_sources(command, ws) == {target.format(ws=ws): [word.format(ws=ws) for word in expected]}


def test_a_local_source_in_an_unknown_directory_is_left_out(tmp_path):
    assert pip_sources("pip install --no-index -f wheels -f /opt/wheels foo", None) == \
        {"pip": ["--no-index", "--find-links", "/opt/wheels"]}
    assert pip_sources("cd - && pip install -f wheels foo", tmp_path) == {"pip": []}
    assert pip_sources("cd - && .venv/bin/pip install -f /opt/wheels foo", tmp_path) == {}, "nor where it went"


def test_each_environment_gets_the_sources_of_its_own_install(tmp_path):
    ws = tmp_path / "ws"
    command = ".venv/bin/pip install --no-index -f wheels foo && other/.venv/bin/pip install -i https://m/simple bar"
    sources = pip_sources(command, ws)
    assert env_sources(sources, ws / ".venv") == ["--no-index", "--find-links", str(ws / "wheels")]
    assert env_sources(sources, ws / "other/.venv") == ["--index-url", "https://m/simple"]
    assert env_sources(sources, ws / "third/.venv") == [], "no install of it, and none by bare name"

    activated = pip_sources("source .venv/bin/activate && pip install -f wheels foo", ws)
    assert env_sources(activated, ws / ".venv") == ["--find-links", str(ws / "wheels")], "by bare name"
    mixed = pip_sources(".venv/bin/pip install foo && pip install --no-index -f w bar", ws)
    assert env_sources(mixed, ws / ".venv") == [], "named by path without sources: not the bare pip's"


def test_a_global_pip_gets_the_sources_of_its_own_install():
    sources = pip_sources("pip3 install -i https://m/simple foo && /w/.venv/bin/pip install -f /w/wheels bar", None)
    assert global_sources(sources, ["pip:pip3"]) == ["--index-url", "https://m/simple"]
    assert global_sources(sources, ["pip:/w/.venv/bin/pip"]) == ["--find-links", "/w/wheels"]
    assert global_sources(sources, ["npm"]) == []


@pytest.mark.parametrize("command, managers", [
    ("pip -q install foo", ["pip:pip"]),
    ("python3 -I -m pip --no-cache-dir install foo", ["pip:python3 -m pip"]),
    ("pip --cache-dir /c uninstall -y foo", ["pip:pip"]),
    ("python3 -c 'import pip' install", []),
    ("python3 -m pipx install foo", []),
    ("pip -q download foo", []),
])
def test_a_global_pip_install_is_seen_after_pip_s_own_options(command, managers):
    assert global_managers(command) == managers


def test_a_global_pip_revert_installs_from_the_same_sources():
    command, _ = global_revert("pip:/usr/bin/pip3", {"foo": "1.0"}, {"foo": "1.1", "bar": "2.0"},
                               sources=["--no-index", "--find-links", "/w/wheels"])
    assert command == "/usr/bin/pip3 uninstall -y bar && /usr/bin/pip3 install --no-index --find-links /w/wheels foo==1.0"


def _offline_venv(ws: Path, packages: dict[str, str], wheels: list[str], *, venv: str = ".venv",
                  wheel_dir: str = "wheels") -> None:
    venv = ws / venv
    for name, version in packages.items():
        dist = venv / f"lib/python3.11/site-packages/{name}-{version}.dist-info"
        dist.mkdir(parents=True)
        (dist / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n")
    (venv / "pyvenv.cfg").write_text("home = /usr/bin\n")
    script(venv / "bin/python", OFFLINE_PIP)
    (ws / wheel_dir).mkdir()
    for wheel in wheels:
        (ws / wheel_dir / f"{wheel}-py3-none-any.whl").write_text("")


@posix
@pytest.mark.asyncio
async def test_an_offline_upgrade_is_reverted_from_its_local_wheels(tmp_path, runner):
    ws = tmp_path / "ws"
    ws.mkdir()
    _offline_venv(ws, {"foo": "1.0"}, ["foo-1.0", "foo-1.1", "bar-2.0"])
    um = manager(tmp_path)
    pip = ".venv/bin/python -m pip install --no-index --find-links ./wheels"
    llm = model()
    rounds_of(llm, [bash(f"{pip} foo==1.1", "c1")], [bash(f"{pip} bar==2.0", "c2")])
    ag = agent(ws, um)
    with scripted(llm):
        await run(ag, "upgrade foo", "s1")
        await run(ag, "add bar", "s1")
    assert list_packages(ws / ".venv") == {"bar": "2.0", "foo": "1.1"}

    _, result = await revert(um, [1])
    assert result.status == RevertStatus.COMPLETED, [a.message for op in result.operations for a in op.actions]
    assert list_packages(ws / ".venv") == {"bar": "2.0", "foo": "1.0"}, "bar, installed later, stays"


@posix
@pytest.mark.asyncio
async def test_an_old_version_missing_from_the_source_is_reported_and_can_be_retried(tmp_path, runner):
    ws = tmp_path / "ws"
    ws.mkdir()
    _offline_venv(ws, {"foo": "1.0"}, ["foo-1.1"])
    um = manager(tmp_path)
    with scripted(model(bash(".venv/bin/python -m pip install --no-index -f wheels foo==1.1", "c1"))):
        await run(agent(ws, um), "upgrade foo", "s1")

    _, result = await revert(um, [1])
    [action] = result.operations[0].actions
    assert result.status == RevertStatus.PARTIAL and "foo==1.0" in action.message
    assert f"--find-links {ws / 'wheels'}" in action.message, "the error names where pip looked"

    (ws / "wheels" / "foo-1.0-py3-none-any.whl").write_text("")
    _, retried = await revert(um, [1])
    assert retried.status == RevertStatus.COMPLETED and list_packages(ws / ".venv") == {"foo": "1.0"}


@posix
@pytest.mark.asyncio
async def test_two_environments_of_one_command_reinstall_from_their_own_wheels(tmp_path, runner):
    ws = tmp_path / "ws"
    ws.mkdir()
    _offline_venv(ws, {"foo": "1.0"}, ["foo-1.0", "foo-1.1"])
    _offline_venv(ws, {"bar": "2.0"}, ["bar-2.0", "bar-2.1"], venv="other/.venv", wheel_dir="other-wheels")
    um = manager(tmp_path)
    command = (".venv/bin/python -m pip install --no-index -f ./wheels foo==1.1 && "
               "other/.venv/bin/python -m pip install --no-index -f ./other-wheels bar==2.1")
    with scripted(model(bash(command, "c1"))):
        await run(agent(ws, um), "upgrade both", "s1")
    assert (list_packages(ws / ".venv"), list_packages(ws / "other/.venv")) == ({"foo": "1.1"}, {"bar": "2.1"})

    _, result = await revert(um, [1])
    assert result.status == RevertStatus.COMPLETED, [a.message for op in result.operations for a in op.actions]
    assert (list_packages(ws / ".venv"), list_packages(ws / "other/.venv")) == ({"foo": "1.0"}, {"bar": "2.0"})
