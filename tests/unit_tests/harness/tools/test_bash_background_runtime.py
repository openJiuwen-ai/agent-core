# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Exercise the permission-to-receipt path with a real local shell."""

import asyncio
import json
import os
import shlex
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from openjiuwen.core.events.builtins.event_types.tool_check import ToolCheckOutput
from openjiuwen.core.foundation.llm import ToolCall
from openjiuwen.core.foundation.tool.runtime import ToolRuntime
from openjiuwen.core.runner import Runner
from openjiuwen.core.single_agent import AbilityManager, create_agent_session
from openjiuwen.core.single_agent.agent_callback_manager import AgentCallbackManager
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
from openjiuwen.core.sys_operation import OperationMode, SysOperation, SysOperationCard
from openjiuwen.core.sys_operation.local import shell_operation
from openjiuwen.core.sys_operation.managed_shell import ManagedShellRun
from openjiuwen.harness.tools.shell.bash._tool import BashTool


@pytest_asyncio.fixture
async def background_call(monkeypatch, tmp_path):
    monkeypatch.delenv("OPENJIUWEN_BASH_STRICT", raising=False)
    monkeypatch.setenv("JW_START_NEW_SESSION", "true")
    monkeypatch.setattr(shell_operation, "reserve_shell_spawn", lambda: pytest.fail("used legacy process registry"))
    check = AsyncMock(return_value=ToolCheckOutput(decision="allow"))
    monkeypatch.setattr(Runner, "get_extension_bus", lambda: SimpleNamespace(trigger=check))
    sid = "background-runtime-test"
    manager = AbilityManager(owner_id=sid)
    session = create_agent_session(session_id=sid)
    runtime = ToolRuntime(manager.tool_registry, max_background_tasks=1)
    manager.attach_tool_runtime(runtime)
    operation = SysOperation(SysOperationCard(id=sid, mode=OperationMode.LOCAL))
    tool = BashTool(operation)
    manager.add_ability(tool.card, tool)
    agent = SimpleNamespace(agent_callback_manager=AgentCallbackManager(sid))

    async def call(script, *, timeout=10):
        (tmp_path / "job.py").write_text(script, encoding="utf-8")
        args = [sys.executable, "job.py"]
        command = subprocess.list2cmdline(args) if os.name == "nt" else shlex.join(args)
        request = ToolCall(id="call-1", type="function", name=tool.card.name, arguments=json.dumps({
            "command": command, "workdir": str(tmp_path), "run_in_background": True,
            "shell_type": "cmd" if os.name == "nt" else "sh", "timeout": timeout,
        }))
        ctx = AgentCallbackContext(agent=agent, extra={"origin_turn_id": "turn-1"})
        [result] = await manager.execute(ctx, request, session, parallel_tool_calls=False)
        return result

    try:
        yield runtime, call, sid, check
    finally:
        await runtime.terminate_session(sid)
        manager.remove_ability(tool.card.name)


@pytest.mark.asyncio
@pytest.mark.parametrize("receipt_first", [True, False])
async def test_single_run_and_completion_after_both_signals(background_call, tmp_path, receipt_first):
    runtime, call, sid, _ = background_call
    completed = asyncio.Queue()
    runtime.set_task_completed_callback(completed.put_nowait)
    result, receipt = await call("""
from pathlib import Path
import sys
import time
with Path('runs').open('a') as log:
    log.write('once\\n')
while not Path('release').exists():
    time.sleep(0.01)
print('x' * 75000 + 'stdout-tail', flush=True)
print('y' * 75000 + 'stderr-tail', file=sys.stderr, flush=True)
""")
    task_id = result.data["background_task_id"]
    assert receipt.tool_call_id == "call-1"
    assert receipt.content == f"started background job {task_id}"
    assert receipt.metadata == {"background_task_id": task_id, "background_pending": True}
    await runtime.abort_turn(sid, "turn-1")
    assert [task.task_id for task in runtime.list_running_tasks(sid)] == [task_id]

    if receipt_first:
        runtime.mark_receipt_written(task_id)
    assert completed.empty()
    (tmp_path / "release").touch()
    event = await asyncio.wait_for(runtime.wait(task_id), 8)
    if not receipt_first:
        assert completed.empty()
        runtime.mark_receipt_written(task_id)
    runtime.mark_receipt_written(task_id)
    assert await asyncio.wait_for(completed.get(), 3) == event
    assert event.status == "completed" and event.exit_code == 0
    assert event.truncated and len(event.output_excerpt) <= 4000
    assert "stdout-tail" in event.output_excerpt and "stderr-tail" in event.output_excerpt
    assert (tmp_path / "runs").read_text() == "once\n"
    assert completed.empty()


@pytest.mark.asyncio
async def test_denial_capacity_and_silent_cancellation(background_call, tmp_path):
    runtime, call, sid, check = background_call
    completed = asyncio.Queue()
    runtime.set_task_completed_callback(completed.put_nowait)
    script = "from pathlib import Path; import time; Path('started').touch(); time.sleep(30)"
    check.return_value = ToolCheckOutput(decision="deny", reason="not approved")
    _, denied = await call(script)
    assert denied.content == "[PERMISSION_DENIED] not approved"
    assert not (tmp_path / "started").exists() and not runtime.list_running_tasks(sid)

    check.return_value = ToolCheckOutput(decision="allow")
    result, _ = await call(script)
    task_id = result.data["background_task_id"]
    saturated, message = await call(script)
    assert not saturated.success and "Too many background tasks" in message.content
    assert not message.metadata
    assert await runtime.cancel_task(task_id) == "cancelled"
    assert await runtime.cancel_task(task_id) == "already_terminal"
    runtime.mark_receipt_written(task_id)
    assert not runtime.list_running_tasks(sid) and completed.empty()

    result, _ = await call(script)
    await runtime.discard_receipt(result.data["background_task_id"])
    result, _ = await call(script)
    old_id = result.data["background_task_id"]
    await runtime.terminate_session(sid)
    runtime.mark_receipt_written(old_id)
    assert runtime.get_task(old_id) is None and completed.empty()


@pytest.mark.asyncio
async def test_abort_before_handoff_reaps_process(background_call, monkeypatch, tmp_path):
    runtime, call, sid, _ = background_call
    completed = asyncio.Queue()
    runtime.set_task_completed_callback(completed.put_nowait)
    spawned = asyncio.Queue()

    async def pause_before_ready(self, process, encoding):
        spawned.put_nowait(process)
        await asyncio.Event().wait()

    monkeypatch.setattr(ManagedShellRun, "collect", pause_before_ready)
    calling = asyncio.create_task(call("""
from pathlib import Path
import subprocess
import sys
import time
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
Path('child.tmp').write_text(str(child.pid))
Path('child.tmp').rename('child.pid')
time.sleep(30)
"""))
    process = await asyncio.wait_for(spawned.get(), 5)
    marker = tmp_path / "child.pid"
    async with asyncio.timeout(5):
        while not marker.exists():
            await asyncio.sleep(0.02)
    pid = int(marker.read_text())
    assert process.returncode is None
    await runtime.abort_turn(sid, "turn-1")
    with pytest.raises(asyncio.CancelledError):
        await calling
    assert process.returncode is not None and completed.empty()

    if os.name == "nt":
        listing = subprocess.check_output(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
        )
        assert f'"{pid}"'.encode() not in listing
    else:
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, check=False)
        assert not state.stdout.strip() or state.stdout.strip().startswith(b"Z")


@pytest.mark.asyncio
async def test_hard_timeout_reports_after_output_and_cleanup(background_call):
    runtime, call, sid, _ = background_call
    completed = asyncio.Queue()
    runtime.set_task_completed_callback(completed.put_nowait)
    result, _ = await call("import time; print('before-timeout', flush=True); time.sleep(30)", timeout=2)
    runtime.mark_receipt_written(result.data["background_task_id"])
    event = await asyncio.wait_for(completed.get(), 8)
    assert event.status == "timed_out" and event.exit_code is not None
    assert "before-timeout" in event.output_excerpt and not runtime.list_running_tasks(sid)
