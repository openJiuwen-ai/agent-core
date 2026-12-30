# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Exercise the permission-to-receipt path with a real local shell."""

import asyncio
import json
import os
import shlex
import shutil
import subprocess
import sys
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from openjiuwen.core.events.builtins.event_types.tool_check import ToolCheckOutput
from openjiuwen.core.foundation.llm import ToolCall
from openjiuwen.core.foundation.tool import ToolExposure
from openjiuwen.core.foundation.tool.execution_context import bind_tool_execution_context
from openjiuwen.core.single_agent.tool_runtime import ToolRuntime
from openjiuwen.core.runner import Runner
from openjiuwen.core.single_agent import AbilityManager, create_agent_session
from openjiuwen.core.single_agent.agent_callback_manager import AgentCallbackManager
from openjiuwen.core.single_agent.background_notices import BackgroundNoticeArbiter
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
from openjiuwen.core.sys_operation import LocalWorkConfig, OperationMode, SysOperation, SysOperationCard
from openjiuwen.core.sys_operation import _process_owner, shell_process_registry
from openjiuwen.core.sys_operation.local import shell_operation
from openjiuwen.core.sys_operation.local.process_launcher import bind_process_launcher
from openjiuwen.core.sys_operation.managed_shell import ManagedShellRun
from openjiuwen.harness.rails.progressive_tool_rail import ProgressiveToolRail
from openjiuwen.harness.schema.config import DeepAgentConfig
from openjiuwen.harness.tools.shell.bash._tool import BashTool
from openjiuwen.harness.tools.shell.powershell._tool import PowerShellTool


_EXPECTED_RECEIPT = (
    "Started background job {task_id}. You will be notified automatically when it finishes. "
    "Do not poll the job, search for output files, or run sleep to wait. "
    "If the user asked for the task ID, report it now. If there is no other work, end this turn."
)


@pytest_asyncio.fixture
async def background_call(monkeypatch, tmp_path, request):
    use_powershell = getattr(request, "param", None) == "powershell"
    if use_powershell and not (shutil.which("pwsh") or shutil.which("powershell")):
        pytest.skip("A local PowerShell executable is required")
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
    if use_powershell:
        # Explicitly authorize the cmdlets and executables used by this fixture.
        config = LocalWorkConfig(shell_allowlist=["Add-Content", "Write-Output", "python", "&"])
    else:
        config = LocalWorkConfig()
    operation = SysOperation(SysOperationCard(id=sid, mode=OperationMode.LOCAL, work_config=config))
    tool = PowerShellTool(operation) if use_powershell else BashTool(operation)
    policy = tool.card.background
    assert ToolRuntime._foreground_wait(tool, policy, {}) == 60
    assert ToolRuntime._foreground_wait(tool, policy.model_copy(update={"allow_auto_background": False}), {}) is None
    manager.add_ability(tool.card, tool)
    agent = SimpleNamespace(agent_callback_manager=AgentCallbackManager(sid), ability_manager=manager)

    call_count = 0

    async def call(script, *, timeout=10, background=True, auto_after_ms=None,
                   background_key="run_in_background", allow_launch=True, call_id="call-1", deferred=False):
        nonlocal call_count
        call_count += 1
        tool.card.background.auto_background_after_ms = auto_after_ms
        manager.add(tool.card)
        inputs = {"command": script, "workdir": str(tmp_path), "timeout": timeout}
        if not use_powershell:
            source = tmp_path / f"job_{call_count}.py"
            source.write_text(script, encoding="utf-8")
            args = [sys.executable, source.name]
            inputs["command"] = subprocess.list2cmdline(args) if os.name == "nt" else shlex.join(args)
            inputs["shell_type"] = "cmd" if os.name == "nt" else "sh"
        if background is not None:
            inputs[background_key] = background
        name = tool.card.name
        if deferred:
            monkeypatch.setattr(tool.card, "exposure", ToolExposure.DEFERRED)
            rail = ProgressiveToolRail(DeepAgentConfig(progressive_tool_enabled=True))
            rail.init(agent)
            request.addfinalizer(lambda: rail.uninit(agent))
            await rail._search_tools(name, session=session)
            name, inputs = "tool_call", {"name": name, "args": inputs}
        tool_call = ToolCall(id=call_id, type="function", name=name, arguments=json.dumps(inputs))
        ctx = AgentCallbackContext(
            agent=agent, extra={"origin_turn_id": "turn-1", "_allow_background_launch": allow_launch},
        )
        [result] = await manager.execute(ctx, tool_call, session, parallel_tool_calls=False)
        return result

    try:
        yield runtime, call, sid, check
    finally:
        await runtime.terminate_session(sid)
        manager.remove_ability(tool.card.name)


@pytest.mark.asyncio
@pytest.mark.parametrize("background_call,script,written", [
    ("powershell", "Write-Output done; while (-not (Test-Path 'release')) { Start-Sleep -Milliseconds 20 }", True),
    ("bash", "import os, time\nwhile not os.path.exists('release'): time.sleep(0.02)\nprint('done')", True),
    ("bash", "import time; time.sleep(30)", False),
], indirect=["background_call"])
async def test_deferred_shell_receipt_survives_wrapper(background_call, script, written, tmp_path):
    runtime, call, sid, _ = background_call
    notices = BackgroundNoticeArbiter(sid, runtime)
    turn = notices.begin_turn("turn-1")
    completed = asyncio.Queue()
    runtime.set_task_completed_callback(completed.put_nowait)
    _, message = await call(script, deferred=True)
    assert message.metadata.get("background_pending"), message.content
    [pending] = runtime.unwritten_receipts(sid, turn.turn_id)
    assert message.tool_call_id == "call-1" and pending.tool_call_id == "call-1:target"
    assert pending.task_id in message.content
    context = SimpleNamespace(get_messages=lambda: [message] if written else [])
    await notices.settle_receipts(turn, context, discard_missing=True)
    if not written:
        assert not runtime.list_running_tasks(sid) and completed.empty()
        return
    (tmp_path / "release").touch()
    event = await asyncio.wait_for(completed.get(), 5)
    assert event.task_id == pending.task_id and event.status == "completed"
    assert event.output_excerpt.strip() == "done" and completed.empty()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["foreground", "explicit", "automatic", "cancel", "timeout"])
async def test_managed_shell_host_context_covers_invoke(background_call, monkeypatch, tmp_path, mode):
    runtime, call, sid, _ = background_call
    runtime.set_task_completed_callback(lambda event: None)
    events = []
    tool = Runner.resource_mgr.get_tool(tool_id=f"bash_{sid}")
    invoke = tool.invoke

    @asynccontextmanager
    async def guard(*, tool_name, inputs, session, tool_call_id):
        assert tool_name == "bash" and tool_call_id == "call-1"
        assert session.get_session_id() == sid
        events.append(("enter", asyncio.current_task(), inputs, session))
        try:
            yield
        finally:
            await asyncio.sleep(0)  # Host cleanup may itself need to await.
            events.append(("exit", asyncio.current_task()))

    async def guarded_invoke(inputs, **kwargs):
        assert events == [("enter", asyncio.current_task(), inputs, kwargs["session"])]
        assert kwargs["_tool_callback_context"].extra["origin_turn_id"] == "turn-1"
        events.append(("invoke", asyncio.current_task()))
        return await invoke(inputs, **kwargs)

    monkeypatch.setattr(tool, "accepts_tool_callback_context", True, raising=False)
    monkeypatch.setattr(tool, "invoke", guarded_invoke)
    script = "from pathlib import Path; import time\nwhile not Path('release').exists(): time.sleep(0.01)"
    if mode == "foreground":
        (tmp_path / "release").touch()
    with bind_tool_execution_context(guard):
        result, _ = await call(
            script, background=mode in ("explicit", "cancel", "timeout"),
            auto_after_ms=10 if mode == "automatic" else 60_000, timeout=1 if mode == "timeout" else 10,
        )
    assert result.success, result.error
    if mode != "foreground":
        assert [event[0] for event in events] == ["enter", "invoke"]
        task_id = result.data["background_task_id"]
        if mode == "cancel":
            assert await runtime.cancel_task(task_id) == "cancelled"
        else:
            if mode != "timeout":
                (tmp_path / "release").touch()
            event = await asyncio.wait_for(runtime.wait(task_id), 8)
            assert event.status == ("timed_out" if mode == "timeout" else "completed")
    assert [event[0] for event in events] == ["enter", "invoke", "exit"]
    assert events[0][1] is events[-1][1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("background_call", "script"),
    [("bash", "from pathlib import Path; Path('started').touch()"), ("powershell", "Add-Content started launched")],
    indirect=["background_call"],
)
async def test_managed_shell_host_denial_prevents_launch(background_call, tmp_path, script):
    runtime, call, sid, _ = background_call
    runtime.set_task_completed_callback(lambda event: None)

    @asynccontextmanager
    async def deny(**kwargs):
        if kwargs["tool_name"] in ("bash", "powershell"):
            raise PermissionError("blocked by host")
        yield

    with bind_tool_execution_context(deny):
        result, _ = await call(script)
    assert not result.success and "blocked by host" in result.error
    assert not (tmp_path / "started").exists()
    assert not runtime.list_running_tasks(sid)


@pytest.mark.asyncio
async def test_posix_owner_opt_out_preserves_foreground(background_call, monkeypatch, tmp_path):
    runtime, call, sid, _ = background_call
    completed = asyncio.Queue()
    runtime.set_task_completed_callback(completed.put_nowait)
    monkeypatch.setenv("JW_START_NEW_SESSION", "false")
    if os.name == "nt":
        monkeypatch.setattr(_process_owner, "os", SimpleNamespace(name="posix", getenv=os.getenv))
    monkeypatch.setattr(shell_operation, "reserve_shell_spawn", shell_process_registry.reserve_shell_spawn)
    script = "from pathlib import Path; p = Path('started'); p.open('a').write('x'); print('FG-OK')"

    foreground, message = await call(script, background=None, auto_after_ms=1)
    assert foreground.success and "FG-OK" in message.content and not message.metadata
    rejected, message = await call(script, background=True)
    assert not rejected.success and "process-tree ownership" in message.content
    assert (tmp_path / "started").read_text() == "x"
    assert not runtime.list_running_tasks(sid) and completed.empty()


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
    assert receipt.role == "tool" and receipt.content == _EXPECTED_RECEIPT.format(task_id=task_id)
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
async def test_denial_capacity_and_cancellation_before_receipt(background_call, tmp_path):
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

    # Capacity limits handoff, not fast foreground calls.
    fast, message = await call("print('before-tail-' + 'x' * 5000)", background=None, auto_after_ms=4000)
    assert fast.success and not message.metadata
    assert "before-tail-" + "x" * 5000 in message.content
    saturated, message = await call(script, background=False, auto_after_ms=200)
    assert not saturated.success and "Too many background tasks" in message.content
    assert not message.metadata
    assert [task.task_id for task in runtime.list_running_tasks(sid)] == [task_id]

    assert await runtime.cancel_task(task_id) == "cancelled"
    assert await runtime.cancel_task(task_id) == "already_terminal"
    assert completed.empty()
    runtime.mark_receipt_written(task_id)
    event = await asyncio.wait_for(completed.get(), 2)
    assert event.task_id == task_id and event.status == "cancelled"
    assert not runtime.list_running_tasks(sid) and completed.empty()

    result, _ = await call(script)
    await runtime.discard_receipt(result.data["background_task_id"])
    result, _ = await call(script)
    old_id = result.data["background_task_id"]
    await runtime.terminate_session(sid)
    runtime.mark_receipt_written(old_id)
    assert runtime.get_task(old_id) is None and completed.empty()


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit", [True, False])
async def test_abort_before_handoff_reaps_process(background_call, monkeypatch, tmp_path, explicit):
    runtime, call, sid, _ = background_call
    completed = asyncio.Queue()
    runtime.set_task_completed_callback(completed.put_nowait)
    spawned = asyncio.Queue()
    collect = ManagedShellRun.collect

    async def observe_spawn(self, process, encoding):
        spawned.put_nowait(process)
        if explicit:
            await asyncio.Event().wait()  # Abort while explicit handoff is still preparing.
        await collect(self, process, encoding)

    monkeypatch.setattr(ManagedShellRun, "collect", observe_spawn)
    calling = asyncio.create_task(call("""
from pathlib import Path
import subprocess
import sys
import time
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
Path('child.tmp').write_text(str(child.pid))
Path('child.tmp').rename('child.pid')
time.sleep(30)
""", background=explicit, auto_after_ms=None if explicit else 5000))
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

    _assert_child_stopped(pid)


def _assert_child_stopped(pid):
    if os.name == "nt":
        listing = subprocess.check_output(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
        )
        assert f'"{pid}"'.encode() not in listing
    else:
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, check=False)
        assert not state.stdout.strip() or state.stdout.strip().startswith(b"Z")


@pytest.fixture(
    params=[
        pytest.param(False, id="direct"),
        pytest.param(True, id="host-launcher", marks=pytest.mark.skipif(os.name != "nt", reason="Windows Job")),
    ]
)
def shell_launcher(request):
    if not request.param:
        yield
        return

    from openjiuwen.core.sys_operation._windows_process_job import WindowsProcessJob

    # Keep the host Job open through the assertions so only the runtime can reap the tree.
    host = WindowsProcessJob()

    async def launch(factory, *args, **options):
        child = await factory(*args, **options, **host.spawn_options())
        host.attach(child.pid)
        host.start()
        return child

    try:
        with bind_process_launcher(launch):
            yield
    finally:
        host.close()


@pytest.mark.usefixtures("shell_launcher")
@pytest.mark.asyncio
@pytest.mark.parametrize("background_call", ["bash", "powershell"], indirect=True)
async def test_manual_background_keeps_process_and_removal_does_not_ack_notice(background_call, tmp_path, request):
    runtime, call, sid, _ = background_call
    notices = asyncio.Queue()
    updates = asyncio.Queue()
    runtime.set_task_completed_callback(notices.put_nowait)
    runtime.set_task_state_callback(updates.put_nowait, allow_manual=True)
    command = """
from pathlib import Path
import os, time
print(f'before:{os.getpid()}', flush=True)
with Path('pids').open('a') as log:
    log.write(str(os.getpid()) + '\\n')
while not Path('release').exists():
    time.sleep(0.02)
print(f'after:{os.getpid()}')
"""
    if request.node.callspec.params["background_call"] == "powershell":
        command = """
Add-Content -Path 'pids' -Value $PID
Write-Output "before:$PID"
while (-not (Test-Path 'release')) { Start-Sleep -Milliseconds 20 }
Write-Output "after:$PID"
"""
    async with asyncio.timeout(15):
        job = asyncio.create_task(call(command, background=False, auto_after_ms=None))
        ready = await updates.get()
        assert ready.kind == "candidate"
        assert vars(ready) == {"kind": "candidate"}
        [candidate] = runtime.list_tasks(sid).candidates
        assert candidate.tool_call_id == "call-1"
        assert not runtime.list_tasks(sid).tasks
        while not (tmp_path / "pids").exists():
            await asyncio.sleep(0.01)
        assert await runtime.request_background(sid, "old", ["call-1"]) == {"call-1": ("unavailable", None)}
        assert await runtime.request_background("other", "turn-1", ["call-1"]) == {"call-1": ("unavailable", None)}
        first, again = await asyncio.gather(*(
            runtime.request_background(sid, "turn-1", ["call-1"]) for _ in range(2)
        ))
        result, receipt = await job
        task_id = result.data["background_task_id"]
        assert receipt.tool_call_id == "call-1"
        assert first == again == {"call-1": ("backgrounded", task_id)}
        assert (await updates.get()).kind == "withdrawn"
        assert vars(await updates.get()) == {"kind": "task"}
        [launched] = runtime.list_tasks(sid).tasks
        assert launched.started_at and launched.elapsed_ms > 0
        assert launched.command and launched.task_id == task_id
        assert not runtime.remove_finished_task(sid, task_id)
        assert not runtime.remove_finished_task(sid, "missing")
        assert updates.empty()
        assert not runtime.list_tasks(sid).candidates
        assert await runtime.request_background(sid, "turn-1", ["call-1"]) == {
            "call-1": ("already_backgrounded", task_id)
        }
        await runtime.abort_turn(sid)
        (tmp_path / "release").touch()
        assert vars(await updates.get()) == {"kind": "task"}
        [done] = runtime.list_tasks(sid).tasks
        [pid] = (tmp_path / "pids").read_text().splitlines()
        assert done.status == "completed" and done.elapsed_ms >= launched.elapsed_ms
        assert done.started_at == launched.started_at
        assert f"before:{pid}" in done.output_excerpt and f"after:{pid}" in done.output_excerpt
        assert notices.empty() and runtime.list_tasks(sid).tasks == (done,)
        assert "revision" not in vars(done) and "revision" not in vars(runtime.list_tasks(sid))
        assert not runtime.remove_finished_task("other", task_id)
        assert runtime.list_tasks(sid).tasks == (done,) and updates.empty()
        assert runtime.remove_finished_task(sid, task_id)
        assert (await updates.get()).kind == "removed"
        assert not runtime.remove_finished_task(sid, task_id)
        assert not runtime.list_tasks(sid).tasks
        runtime.mark_receipt_written(task_id)
        assert await notices.get() == done
        assert not runtime.list_tasks(sid).tasks and updates.empty() and notices.empty()


@pytest.mark.asyncio
async def test_remove_finished_task_preserves_other_records_and_notices(background_call):
    runtime, call, sid, _ = background_call
    notices = asyncio.Queue()
    runtime.set_task_completed_callback(notices.put_nowait)
    async with asyncio.timeout(15):
        for key, script in (("a", "print('first')"), ("b", "raise SystemExit(1)")):
            result, _ = await call(script, call_id=key)
            await runtime.wait(result.data["background_task_id"])
        first, second = runtime.list_tasks(sid).tasks
        assert (first.status, second.status) == ("completed", "failed")
        assert runtime.remove_finished_task(sid, second.task_id)
        assert runtime.list_tasks(sid).tasks == (first,)
        for event in (first, second):
            runtime.mark_receipt_written(event.task_id)
            assert await notices.get() == event
        assert runtime.list_tasks(sid).tasks == (first,) and notices.empty()


@pytest.mark.asyncio
async def test_manual_cancel_without_receipt_leaves_other_call_running(background_call, tmp_path):
    runtime, call, sid, _ = background_call
    notices, updates = asyncio.Queue(), asyncio.Queue()
    runtime.set_task_completed_callback(notices.put_nowait)
    runtime.set_task_state_callback(updates.put_nowait, allow_manual=True)
    script = "import time; time.sleep(25)"
    async with asyncio.timeout(12):
        calls = [asyncio.create_task(call(script, background=False, call_id=key)) for key in ("a", "b")]
        assert [(await updates.get()).kind for _ in calls] == ["candidate", "candidate"]
        assert {task.tool_call_id for task in runtime.list_tasks(sid).candidates} == {"a", "b"}
        statuses = await runtime.request_background(sid, "turn-1", ["a", "b"])
        assert sorted(item[0] for item in statuses.values()) == ["at_capacity", "backgrounded"]
        chosen, other = sorted(statuses, key=lambda k: statuses[k][0], reverse=True)
        first_id = statuses[chosen][1]
        assert await runtime.cancel_task(first_id) == "cancelled"
        assert await runtime.cancel_task(first_id) == "already_terminal"
        assert runtime.list_tasks(sid).tasks[0].status == "cancelled"
        assert runtime.list_tasks(sid).candidates[0].tool_call_id == other
        statuses = await runtime.request_background(sid, "turn-1", [other])
        await asyncio.gather(*calls)
        assert runtime.remove_finished_task(sid, first_id)
        [running] = runtime.list_tasks(sid).tasks
        assert statuses[other] == ("backgrounded", running.task_id)
        await runtime.terminate_session(sid)
        assert not runtime.list_tasks(sid).tasks and notices.empty()


@pytest.mark.asyncio
async def test_cancel_during_final_cleanup_preserves_natural_completion(background_call, monkeypatch):
    runtime, call, sid, _ = background_call
    notices = asyncio.Queue()
    runtime.set_task_completed_callback(notices.put_nowait)
    exited, release = asyncio.Event(), asyncio.Event()
    collect = ManagedShellRun.collect

    async def pause_after_exit(shell, process, encoding):
        await collect(shell, process, encoding)
        exited.set()
        await release.wait()

    monkeypatch.setattr(ManagedShellRun, "collect", pause_after_exit)
    async with asyncio.timeout(10):
        result, _ = await call("print('finished')")
        task_id = result.data["background_task_id"]
        runtime.mark_receipt_written(task_id)
        await exited.wait()
        cancel = asyncio.create_task(runtime.cancel_task(task_id))
        await asyncio.sleep(0)
        assert not cancel.done()
        release.set()
        assert await cancel == "already_terminal"
        event = await notices.get()
        assert event.status == "completed" and event.exit_code == 0
        assert runtime.list_tasks(sid).tasks == (event,)


@pytest.mark.asyncio
@pytest.mark.parametrize("auto_after_ms", [None, 250])
async def test_manual_request_around_exit_or_auto_deadline(background_call, auto_after_ms):
    runtime, call, sid, _ = background_call
    updates, notices = asyncio.Queue(), asyncio.Queue()
    runtime.set_task_completed_callback(notices.put_nowait)
    runtime.set_task_state_callback(updates.put_nowait, allow_manual=True)
    async with asyncio.timeout(10):
        job = asyncio.create_task(call(
            "import time; time.sleep(.6); print('done')", background=False, auto_after_ms=auto_after_ms,
        ))
        assert (await updates.get()).kind == "candidate"
        if auto_after_ms is None:
            _, result = await job
            assert not result.metadata and "done" in result.content
            assert (await updates.get()).kind == "withdrawn"
            assert await runtime.request_background(sid, "turn-1", ["call-1"]) == {"call-1": ("unavailable", None)}
            assert not runtime.list_tasks(sid).tasks and notices.empty() and updates.empty()
            return
        await asyncio.sleep(auto_after_ms / 1000)
        decision = await runtime.request_background(sid, "turn-1", ["call-1"])
        result, receipt = await job
        task_id = result.data["background_task_id"]
        assert decision["call-1"] in {("backgrounded", task_id), ("already_backgrounded", task_id)}
        assert receipt.content == _EXPECTED_RECEIPT.format(task_id=task_id)
        runtime.mark_receipt_written(task_id)
        assert (await notices.get()).task_id == task_id
        assert [(await updates.get()).kind for _ in range(3)] == ["withdrawn", "task", "task"]
        assert notices.empty() and updates.empty()


@pytest.mark.asyncio
async def test_state_observer_failure_does_not_affect_auto_handoff(background_call):
    runtime, call, sid, _ = background_call
    notices = asyncio.Queue()
    runtime.set_task_completed_callback(notices.put_nowait)

    def broken(_):
        raise RuntimeError("observer offline")

    runtime.set_task_state_callback(broken, allow_manual=True)
    result, _ = await call("import time;time.sleep(.35);print('ok')", background=False, auto_after_ms=100)
    task_id = result.data["background_task_id"]
    runtime.mark_receipt_written(task_id)
    done = await asyncio.wait_for(notices.get(), 8)
    assert done.status == "completed" and done.output_excerpt.strip() == "ok"
    assert runtime.list_tasks(sid).tasks == (done,)


@pytest.mark.asyncio
async def test_automatic_handoff_preserves_pid_and_output(background_call, tmp_path):
    runtime, call, sid, _ = background_call
    completed = asyncio.Queue()
    runtime.set_task_completed_callback(completed.put_nowait)
    result, receipt = await call("""
from pathlib import Path
import os
import time
with Path('pids').open('a') as log:
    log.write(str(os.getpid()) + '\\n')
print('before-handoff', flush=True)
while not Path('release').exists():
    time.sleep(0.01)
print(f'after-handoff:{os.getpid()}', flush=True)
""", background=False, auto_after_ms=400)
    assert result.success, result.error
    task_id = result.data["background_task_id"]
    assert receipt.metadata == {"background_task_id": task_id, "background_pending": True}
    await runtime.abort_turn(sid, "turn-1")
    assert runtime.list_running_tasks(sid)
    runtime.mark_receipt_written(task_id)
    (tmp_path / "release").touch()
    event = await asyncio.wait_for(completed.get(), 8)
    [pid] = (tmp_path / "pids").read_text().splitlines()
    assert event.status == "completed"
    assert "before-handoff" in event.output_excerpt and f"after-handoff:{pid}" in event.output_excerpt


@pytest.mark.asyncio
@pytest.mark.parametrize("auto_after_ms", [2000, 2500])
async def test_hard_deadline_precedes_or_ties_handoff(background_call, monkeypatch, auto_after_ms):
    runtime, call, sid, _ = background_call
    completed = asyncio.Queue()
    runtime.set_task_completed_callback(completed.put_nowait)
    spawned = []
    collect = ManagedShellRun.collect

    async def observe_spawn(self, process, encoding):
        spawned.append(process)
        await collect(self, process, encoding)

    monkeypatch.setattr(ManagedShellRun, "collect", observe_spawn)
    result, message = await call("import time; time.sleep(30)", timeout=2,
                                 background=False, auto_after_ms=auto_after_ms)
    assert not result.success and "execution timeout" in message.content and not message.metadata
    [process] = spawned
    assert process.returncode is not None and completed.empty() and not runtime.list_running_tasks(sid)


@pytest.mark.asyncio
@pytest.mark.parametrize("handoff", ["explicit", "auto", "manual"])
async def test_hard_timeout_reports_after_output_and_cleanup(background_call, handoff):
    runtime, call, sid, _ = background_call
    completed = asyncio.Queue()
    runtime.set_task_completed_callback(completed.put_nowait)
    updates = asyncio.Queue()
    if handoff == "manual":
        runtime.set_task_state_callback(updates.put_nowait, allow_manual=True)
    job = asyncio.create_task(call(
        "import time; print('before-timeout', flush=True); time.sleep(30)",
        timeout=2, background=handoff == "explicit", auto_after_ms=400 if handoff == "auto" else None,
    ))
    if handoff == "manual":
        assert (await asyncio.wait_for(updates.get(), 5)).kind == "candidate"
        decision = await runtime.request_background(sid, "turn-1", ["call-1"])
        assert decision["call-1"][0] == "backgrounded"
    result, _ = await job
    runtime.mark_receipt_written(result.data["background_task_id"])
    event = await asyncio.wait_for(completed.get(), 8)
    assert event.status == "timed_out" and event.exit_code is not None
    assert "before-timeout" in event.output_excerpt and not runtime.list_running_tasks(sid)
    assert runtime.list_tasks(sid).tasks == (event,)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("background_call", "background_key", "explicit", "exit_code"),
    [("powershell", "run_in_background", True, 0), ("powershell", "background", True, 0),
     ("powershell", "run_in_background", False, 7)],
    indirect=["background_call"],
)
async def test_powershell_background_contract(background_call, tmp_path, background_key, explicit, exit_code):
    runtime, call, sid, check = background_call
    completed = asyncio.Queue()
    runtime.set_task_completed_callback(completed.put_nowait)
    command = f"""
Add-Content -Path 'ps-runs' -Value $PID
while (-not (Test-Path 'release')) {{ Start-Sleep -Milliseconds 20 }}
[Console]::Out.WriteLine(('x' * 75000) + "stdout-$PID")
[Console]::Error.WriteLine(('y' * 75000) + 'stderr-tail')
exit {exit_code}
"""
    if explicit:
        check.return_value = ToolCheckOutput(decision="deny", reason="not approved")
        _, denied = await call(command)
        assert denied.content == "[PERMISSION_DENIED] not approved"
        check.return_value = ToolCheckOutput(decision="allow")
        invalid, message = await call(" ")
        assert not invalid.success and "command cannot be empty" in message.content
        blocked, message = await call("Write-Warning 'blocked by the local fixture allowlist'")
        assert not blocked.success and "command not allowed by allowlist" in message.content
        assert not message.metadata and not runtime.list_running_tasks(sid)
        paused, message = await call(command, background_key=background_key, allow_launch=False)
        assert not paused.success and "Background execution is paused" in message.content
        assert not (tmp_path / "ps-runs").exists()

    result, receipt = await call(command, background=explicit, background_key=background_key,
                                 auto_after_ms=None if explicit else 450)
    assert result.success, receipt.content
    task_id = result.data["background_task_id"]
    assert receipt.content == _EXPECTED_RECEIPT.format(task_id=task_id)
    assert receipt.tool_call_id == "call-1"
    assert receipt.metadata == {"background_task_id": task_id, "background_pending": True}
    runtime.mark_receipt_written(task_id)
    (tmp_path / "release").touch()
    event = await asyncio.wait_for(completed.get(), 8)
    [pid] = (tmp_path / "ps-runs").read_text().splitlines()
    assert event.task_id == task_id and event.exit_code == exit_code
    assert event.status == ("completed" if exit_code == 0 else "failed")
    assert event.error == (None if exit_code == 0 else f"Command exited with code {exit_code}")
    assert event.truncated and len(event.output_excerpt) <= 4000
    assert f"stdout-{pid}" in event.output_excerpt and "stderr-tail" in event.output_excerpt
    assert completed.empty()

    if not explicit:
        foreground, message = await call("Write-Output 'foreground'", background=False, auto_after_ms=5000)
        assert foreground.success and not message.metadata and "Stdout: foreground" in message.content


@pytest.mark.asyncio
@pytest.mark.parametrize("background_call", ["powershell"], indirect=True)
@pytest.mark.usefixtures("shell_launcher")
@pytest.mark.parametrize("stop", ["timeout", "cancel", "terminate"])
async def test_powershell_background_stops_process_tree(background_call, tmp_path, monkeypatch, stop):
    runtime, call, sid, _ = background_call
    completed = asyncio.Queue()
    runtime.set_task_completed_callback(completed.put_nowait)
    processes = []
    collect = ManagedShellRun.collect

    async def observe_spawn(self, process, encoding):
        processes.append(process)
        await collect(self, process, encoding)

    monkeypatch.setattr(ManagedShellRun, "collect", observe_spawn)
    (tmp_path / "child.py").write_text(
        "from pathlib import Path\nimport os, time\n"
        "Path('child.tmp').write_text(str(os.getpid()))\n"
        "Path('child.tmp').rename('child.pid')\nprint('child-started', flush=True)\ntime.sleep(30)\n",
        encoding="utf-8",
    )
    python = sys.executable.replace("'", "''")
    result, _ = await call(f"& '{python}' 'child.py'", timeout=5 if stop == "timeout" else 10)
    assert result.success, result.error
    task_id = result.data["background_task_id"]
    runtime.mark_receipt_written(task_id)
    marker = tmp_path / "child.pid"
    async with asyncio.timeout(5):
        while not marker.exists():
            await asyncio.sleep(0.02)

    if stop == "timeout":
        event = await asyncio.wait_for(completed.get(), 8)
        assert event.task_id == task_id and event.status == "timed_out"
        assert "execution timeout" in event.error and "child-started" in event.output_excerpt
    elif stop == "cancel":
        assert await runtime.cancel_task(task_id) == "cancelled"
        event = await asyncio.wait_for(completed.get(), 2)
        assert event.task_id == task_id and event.status == "cancelled"
    else:
        await runtime.terminate_session(sid)
        assert runtime.get_task(task_id) is None

    [process] = processes
    assert process.returncode is not None and not runtime.list_running_tasks(sid) and completed.empty()
    _assert_child_stopped(int(marker.read_text()))
