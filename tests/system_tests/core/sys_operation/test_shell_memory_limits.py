# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Real memory limits on local commands.

Linux tree limits need a delegated cgroup: set OPENJIUWEN_TEST_CGROUP_PARENT to a
writable cgroup v1 memory or v2 directory. Memory use stays below about 300 MiB.
"""

import asyncio
import os
import subprocess
import sys

import pytest

from openjiuwen.core.sys_operation import LocalWorkConfig, OperationMode, ShellResourceLimits
from openjiuwen.core.sys_operation.local.shell_operation import ShellOperation
from openjiuwen.core.sys_operation.shell_process_registry import (
    SHELL_PROCESS_REGISTRY,
    kill_shell_processes_for_session,
    reset_shell_session_id,
    set_shell_session_id,
)

MIB = 1 << 20
CGROUP_PARENT = os.getenv("OPENJIUWEN_TEST_CGROUP_PARENT")
needs_tree_limit = pytest.mark.skipif(
    os.name != "nt" and not CGROUP_PARENT, reason="requires Windows or OPENJIUWEN_TEST_CGROUP_PARENT")
linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="requires Linux")


def _shell(**limits):
    if limits.get("tree_memory_bytes") and os.name != "nt":
        limits["cgroup_parent"] = CGROUP_PARENT
    return ShellOperation("shell", OperationMode.LOCAL, "limits", LocalWorkConfig(
        shell_allowlist=None, shell_resource_limits=ShellResourceLimits(**limits) if limits else None))


def _python(tmp_path, name, code):
    script = tmp_path / f"{name}.py"
    script.write_text(code, encoding="utf-8")
    return subprocess.list2cmdline([sys.executable, str(script)])


@pytest.fixture
def session():
    token = set_shell_session_id("memory-limit-test")
    yield "memory-limit-test"
    kill_shell_processes_for_session("memory-limit-test")
    reset_shell_session_id(token)


@pytest.fixture
def history_command(tmp_path):
    """The field script: whole-file reads with every exception swallowed."""
    line = '{"role":"user","content":"' + "历史会话 history " * 40 + '"}\n'
    with open(tmp_path / "history.jsonl", "w", encoding="utf-8") as file:
        for _ in range(100 * MIB // len(line.encode())):
            file.write(line)
        file.write("KEYWORD_AT_END\n")
    return _python(tmp_path, "search", f"""
try:
    text = open({str(tmp_path / 'history.jsonl')!r}, encoding='utf-8').read()
    print('found' if 'KEYWORD_AT_END' in text else 'missing')
except Exception:
    print('swallowed')
""")


@pytest.mark.asyncio
async def test_unlimited_command_reads_the_whole_file(session, history_command):
    result = await _shell().execute_cmd(history_command)
    assert result.data.stdout.strip() == "found"
    assert not result.data.memory_limit_exceeded


@needs_tree_limit
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_tree_limit_stops_whole_file_read_and_explains_it(session, history_command, stream):
    shell = _shell(tree_memory_bytes=128 * MIB)
    neighbour = asyncio.create_task(shell.execute_cmd(f'"{sys.executable}" -c "import time; time.sleep(3); print(1)"'))
    if stream:
        chunks = [chunk.data async for chunk in shell.execute_cmd_stream(history_command)]
        stdout = "".join(chunk.text for chunk in chunks if chunk.type == "stdout")
        stderr = "".join(chunk.text for chunk in chunks if chunk.type == "stderr")
    else:
        data = (await shell.execute_cmd(history_command)).data
        assert data.memory_limit_exceeded
        stdout, stderr = data.stdout, data.stderr
    assert "found" not in stdout
    assert "memory limit exceeded" in stderr
    # A concurrent call has its own budget and is not affected.
    result = await neighbour
    assert (result.data.exit_code, result.data.stdout.strip()) == (0, "1")
    assert not result.data.memory_limit_exceeded


@needs_tree_limit
@pytest.mark.asyncio
async def test_tree_limit_covers_the_sum_of_child_processes(session, tmp_path):
    # Each child stays under the limit; only their total exceeds it.
    child = "import time; data = bytearray(b'x') * (60 << 20); time.sleep(2); print('done', flush=True)"
    command = _python(tmp_path, "parent", f"""
import subprocess, sys
children = [subprocess.Popen([sys.executable, '-c', {child!r}]) for _ in range(4)]
print(sum(process.wait() != 0 for process in children))
""")
    result = await _shell(tree_memory_bytes=150 * MIB).execute_cmd(command)
    assert result.data.memory_limit_exceeded
    assert result.data.stdout.count("done") < 4


@needs_tree_limit
@pytest.mark.asyncio
async def test_background_command_remains_limited_and_is_cleaned_up(session, tmp_path):
    marker = tmp_path / "completed"
    command = _python(tmp_path, "background", f"""
import time
time.sleep(1.5)
data = bytearray(b'x') * (300 << 20)
open({str(marker)!r}, 'w').close()
time.sleep(30)
""")
    result = await _shell(tree_memory_bytes=100 * MIB).execute_cmd_background(command, grace=0.5)
    assert result.data.pid
    for _ in range(100):
        await asyncio.sleep(0.1)
        if not SHELL_PROCESS_REGISTRY._owners:
            break
    assert not SHELL_PROCESS_REGISTRY._owners
    assert not marker.exists()


@linux_only
@needs_tree_limit
@pytest.mark.asyncio
@pytest.mark.parametrize("subgroup", ["", "/a/b"])
async def test_stop_removes_members_that_left_the_process_group(session, tmp_path, subgroup):
    before = set(os.listdir(CGROUP_PARENT))
    pid_file = tmp_path / "pid"
    shell = _shell(tree_memory_bytes=100 * MIB)
    # The command may also move itself into a group it creates below its own.
    result = await shell.execute_cmd(
        f"g={CGROUP_PARENT}/$(grep -om1 'jw-shell-[^/]*' /proc/self/cgroup){subgroup}; mkdir -p $g; "
        f"setsid sh -c 'echo $$ > $0/cgroup.procs && echo $$ > {pid_file}; exec sleep 60' $g >/dev/null 2>&1 & "
        "sleep 0.5")
    assert result.data.exit_code == 0
    pid = int(pid_file.read_text())
    os.kill(pid, 0)
    await asyncio.sleep(3)  # The reaper must not release a group with a live member.
    os.kill(pid, 0)
    assert kill_shell_processes_for_session(session) == 1
    assert set(os.listdir(CGROUP_PARENT)) == before


@linux_only
@pytest.mark.asyncio
@pytest.mark.parametrize("new_session", ["true", "false"])
async def test_address_space_limit_is_inherited_but_not_applied_to_the_host(session, monkeypatch, new_session):
    import resource

    monkeypatch.setenv("JW_START_NEW_SESSION", new_session)
    before = resource.getrlimit(resource.RLIMIT_AS)
    code = "import resource; print(resource.getrlimit(resource.RLIMIT_AS)[0]); bytearray(400 << 20)"
    result = await _shell(process_address_space_bytes=300 * MIB).execute_cmd(f'"{sys.executable}" -c "{code}"')
    assert result.data.stdout.strip() == str(300 * MIB)
    assert "MemoryError" in result.data.stderr
    assert resource.getrlimit(resource.RLIMIT_AS) == before


@linux_only
@pytest.mark.asyncio
async def test_unavailable_tree_limit_fails_without_running_the_command(session, tmp_path):
    marker = tmp_path / "ran"
    shell = ShellOperation("shell", OperationMode.LOCAL, "limits", LocalWorkConfig(
        shell_allowlist=None,
        shell_resource_limits=ShellResourceLimits(tree_memory_bytes=MIB, cgroup_parent=str(tmp_path))))
    result = await shell.execute_cmd(f"touch {marker}")
    assert result.code != 0
    assert "not delegated" in result.message
    assert not marker.exists()
