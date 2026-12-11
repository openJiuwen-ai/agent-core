# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Background delivery through real DeepAgent/ReAct turns with a scripted model."""

import asyncio
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from openjiuwen.core.context_engine.context.context import SessionModelContext
from openjiuwen.core.foundation.tool import Tool, ToolBackgroundConfig, ToolCard
from openjiuwen.core.foundation.tool.background_notice import NoticeQueue
from openjiuwen.core.foundation.tool.tool_runtime import ToolRegistry, ToolRuntime
from openjiuwen.core.runner import Runner
from openjiuwen.core.session.agent import create_agent_session
from openjiuwen.core.single_agent.interrupt.state import INTERRUPTION_KEY
from openjiuwen.core.sys_operation import LocalWorkConfig, OperationMode, SysOperationCard
from openjiuwen.core.sys_operation.shell_process_registry import (
    kill_shell_processes_for_session_tree,
    reset_shell_session_id,
    set_shell_session_id,
)
from openjiuwen.harness import create_deep_agent
from openjiuwen.harness.schema.interaction import SendInputRequest
from openjiuwen.harness.tools import BashTool, PowerShellTool
from tests.system_tests.harness.test_steer_inner_loop import _BlockingTool, _build_mock_model
from tests.unit_tests.fixtures.mock_llm import MockLLMModel, create_text_response, create_tool_call_response


async def consume(stream):
    return [chunk async for chunk in stream]


@pytest.mark.asyncio
@pytest.mark.skipif(not (shutil.which("pwsh") or shutil.which("powershell")), reason="requires native PowerShell")
async def test_native_powershell_managed_receipt_and_exit(tmp_path):
    await Runner.start()
    sid = "ps-" + uuid4().hex
    Runner.resource_mgr.add_sys_operation(
        SysOperationCard(id=sid, mode=OperationMode.LOCAL, work_config=LocalWorkConfig(shell_allowlist=[]))
    )
    shell = PowerShellTool(Runner.resource_mgr.get_sys_operation(sid))
    rt = ToolRuntime(
        sid,
        registry=ToolRegistry(lambda name: shell.card),
        steering=NoticeQueue(),
        follow_up=NoticeQueue(),
        workspace=tmp_path,
        on_ready=lambda: None,
    )
    rt.turn_id = "A"
    try:
        receipt = await rt.execute(
            shell,
            {"command": "Write-Output 'native-background-success'", "background": True},
            invoke=shell.invoke,
            tool_call_id="ps-call",
            hard_timeout=15,
            explicit_timeout=None,
        )
        task_id = receipt.data["background_task_id"]
        rt.mark_receipt_written(task_id)
        final = await rt.wait(task_id, 15)
        assert final["status"] == "completed" and final["exit_code"] == 0
        assert (tmp_path / final["output_file"]).read_text(encoding="utf-8").strip() == "native-background-success"
    finally:
        await rt.terminate_session()
        Runner.resource_mgr.remove_sys_operation(sys_operation_id=sid)
        await Runner.stop()


async def start_user(agent, request_id):
    stream = await agent.attach_output()
    reader = asyncio.create_task(consume(stream))
    await agent.send_input(SendInputRequest(request_id=request_id, inputs={"query": "user " + request_id}))
    return reader


class DelayedTool(Tool):
    def __init__(self):
        super().__init__(ToolCard(name="delayed", background=ToolBackgroundConfig(allow_background=True)))
        self.release = asyncio.Event()
        self.calls = 0

    async def invoke(self, inputs, **kwargs):
        self.calls += 1
        await self.release.wait()
        return "result from A"

    async def stream(self, inputs, **kwargs):
        yield await self.invoke(inputs, **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize("cross_turn", [False, True])
async def test_legal_foreground_batch_delivers_once_in_a_or_b(cross_turn):
    await Runner.start()
    agent = None
    slow, foreground = DelayedTool(), _BlockingTool()
    model = MockLLMModel()
    responses = [create_tool_call_response("delayed", '{"run_in_background":true}', tool_call_id="bg-call")]
    if cross_turn:
        responses.append(create_text_response("A finished"))
    responses.extend(
        [create_tool_call_response("blocking_tool", "{}", tool_call_id="fg-call"), create_text_response("all done")]
    )
    model.set_responses(responses)
    try:
        agent = create_deep_agent(
            model=_build_mock_model(model), tools=[slow, foreground], system_prompt="Test", enable_task_loop=False
        )
        wakes, states = [], asyncio.Queue()
        agent.set_background_turn_wakeup_callback(wakes.append)
        agent.set_background_task_state_callback(states.put_nowait)
        await agent.start(session=create_agent_session(session_id="bg-" + uuid4().hex, card=agent.card))
        reader = await start_user(agent, "A")
        if cross_turn:
            await asyncio.wait_for(reader, 10)
            reader = await start_user(agent, "B")
        await asyncio.wait_for(foreground.entered.wait(), 10)
        assert (await states.get())["status"] == "running"
        slow.release.set()
        assert (await asyncio.wait_for(states.get(), 5))["status"] == "completed"
        foreground.gate.set()
        chunks = await asyncio.wait_for(reader, 10)
        notices = [c.payload for c in chunks if getattr(c, "type", "") == "background_tool_notification"]
        assert len(notices) == 1
        assert notices[0]["request_id"] == ("B" if cross_turn else "A")
        assert notices[0]["origin_request_ids"] == ["A"]
        msgs = model.call_history[-1]
        notice = next(i for i, msg in enumerate(msgs) if "result from A" in str(getattr(msg, "content", "")))
        assert msgs[notice].role == "user" and msgs[notice].metadata["tool_call_id"] == "bg-call"
        assert msgs[notice - 1].tool_call_id == "fg-call"
        assert model.call_count == len(responses) and slow.calls == 1 and not wakes
    finally:
        slow.release.set()
        foreground.gate.set()
        if agent is not None:
            await agent.stop()
        await Runner.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("immediate", [True, False])
async def test_real_local_shell_handoff_then_idle_system_turn(tmp_path, immediate):
    await Runner.start()
    agent = None
    sid, op_id = "bg-" + uuid4().hex, "shell-" + uuid4().hex
    Runner.resource_mgr.add_sys_operation(
        SysOperationCard(id=op_id, mode=OperationMode.LOCAL, work_config=LocalWorkConfig(shell_allowlist=[]))
    )
    shell = BashTool(Runner.resource_mgr.get_sys_operation(op_id))
    shell.card.background.auto_background_after_ms = 20
    script = tmp_path / "job.py"
    script.write_text(
        "from pathlib import Path\nimport time\np = Path(__file__).parent\n"
        "with (p / 'starts').open('a') as f: f.write('once\\n')\n"
        "while not (p / 'release').exists(): time.sleep(0.01)\nprint('shell complete')\n",
        encoding="utf-8",
    )
    argv = [sys.executable, str(script)]
    command = subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
    model = MockLLMModel()
    model.set_responses(
        [
            create_tool_call_response(
                "bash", json.dumps({"command": command, "run_in_background": immediate}), tool_call_id="shell-call"
            ),
            create_text_response("user round ended"),
            create_text_response("job reported"),
        ]
    )
    try:
        agent = create_deep_agent(
            model=_build_mock_model(model), tools=[shell], system_prompt="Test", enable_task_loop=False
        )
        wakes, states = asyncio.Queue(), asyncio.Queue()
        agent.set_background_turn_wakeup_callback(wakes.put_nowait, require_request_id=not immediate)
        agent.set_background_task_state_callback(states.put_nowait)
        agent.set_background_output_dir_resolver(lambda session_id: tmp_path)
        await agent.start(session=create_agent_session(session_id=sid, card=agent.card))
        await asyncio.wait_for(await start_user(agent, "A"), 12)
        running = agent.list_background_tasks()
        assert agent.has_background_work()
        assert len(running) == 1 and (await states.get())["status"] == "running"
        assert model.call_count == 2
        assert await agent.attach_output(background_request_id="unoffered") is None
        (tmp_path / "release").touch()
        assert await asyncio.wait_for(wakes.get(), 10) == sid
        if immediate:
            stream = await agent.attach_output()
        else:
            ordinary = await agent.attach_output()
            assert await agent.attach_output(background_request_id="relay-C") is None
            await ordinary.close(abort_active_round=False)
            stream = await agent.attach_output(background_request_id="relay-C")
        chunks = await asyncio.wait_for(consume(stream), 10)
        events = [c.payload for c in chunks if getattr(c, "type", "") == "background_tool_notification"]
        assert len(events) == 1 and events[0]["request_id"] not in (None, "A")
        if not immediate:
            assert events[0]["request_id"] == "relay-C"
        assert events[0]["tool_call_id"] == "shell-call"
        assert "shell complete" in events[0]["content"] and "exit code: 0" in events[0]["content"]
        assert (tmp_path / "starts").read_text().splitlines() == ["once"]
        assert (tmp_path / running[0]["output_file"]).read_text().strip() == "shell complete"
        assert (await states.get())["status"] == "completed" and not agent.list_background_tasks()
        assert not agent.has_background_work()
        assert model.call_count == 3
        system_input = model.call_history[-1][-1]
        assert system_input.role == "user"
        assert system_input.metadata["message_origin"] == "background_tool_notification"
        assert system_input.metadata["origin_request_ids"] == ["A"]
    finally:
        (tmp_path / "release").touch()
        if agent is not None:
            await agent.stop()
        Runner.resource_mgr.remove_sys_operation(sys_operation_id=op_id)
        await Runner.stop()


def python_command(script):
    argv = [sys.executable, str(script)]
    return subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", ["cancel", "stop", "timeout"])
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="uses Linux procfs to check descendant termination")
async def test_real_tree_lifetime(tmp_path, cause):
    await Runner.start()
    sid = "tree-" + uuid4().hex
    Runner.resource_mgr.add_sys_operation(
        SysOperationCard(id=sid, mode=OperationMode.LOCAL, work_config=LocalWorkConfig(shell_allowlist=[]))
    )
    shell = BashTool(Runner.resource_mgr.get_sys_operation(sid))
    rt = ToolRuntime(
        sid,
        registry=ToolRegistry(lambda name: shell.card),
        steering=NoticeQueue(),
        follow_up=NoticeQueue(),
        on_ready=lambda: None,
        workspace=tmp_path,
    )
    rt.turn_id = "A"
    token = set_shell_session_id(sid)
    script = tmp_path / "parent.py"
    script.write_text(
        "from pathlib import Path\nimport os, subprocess, sys, time\nd = Path(__file__).parent\n"
        "if len(sys.argv) == 1:\n"
        "    child = subprocess.Popen([sys.executable, __file__, 'child'])\n"
        "    (d / 'pids').write_text(f'{os.getpid()} {child.pid}')\n"
        "while not (d / 'cleanup').exists(): time.sleep(0.02)\n",
        encoding="utf-8",
    )

    def alive(pid):
        info = Path(f"/proc/{pid}/stat")
        try:
            return info.read_text().split(") ", 1)[1][0] not in ("Z", "X")
        except FileNotFoundError:
            return False

    try:
        reply = await rt.execute(
            shell,
            {"command": python_command(script), "run_in_background": True},
            tool_call_id="tree",
            invoke=shell.invoke,
            hard_timeout=2 if cause == "timeout" else 20,
            explicit_timeout=None,
        )
        task_id = reply.data["background_task_id"]
        rt.mark_receipt_written(task_id)
        async with asyncio.timeout(2):
            while not (tmp_path / "pids").exists() or not (tmp_path / "pids").read_text():
                await asyncio.sleep(0.01)
        pids = (tmp_path / "pids").read_text().split()
        assert len(pids) == 2 and all(map(alive, pids))
        await rt.abort_turn("A")
        assert kill_shell_processes_for_session_tree(sid) == 0 and all(map(alive, pids))
        if cause == "cancel":
            assert await rt.cancel_task(task_id) == "cancelled" and not rt.steering.has_notices()
        elif cause == "stop":
            await rt.terminate_session()
            assert not rt.steering.has_notices() and not rt.follow_up.has_notices()
        else:
            result = await rt.wait(task_id, 5)
            assert result["status"] == "timed_out" and rt.steering.has_notices()
        async with asyncio.timeout(2):
            while any(map(alive, pids)):
                await asyncio.sleep(0.01)
    finally:
        (tmp_path / "cleanup").touch()
        reset_shell_session_id(token)
        await rt.terminate_session()
        Runner.resource_mgr.remove_sys_operation(sys_operation_id=sid)
        await Runner.stop()


@pytest.mark.asyncio
async def test_real_output_quota_stderr_and_start_rejection(tmp_path):
    await Runner.start()
    sid = "output-" + uuid4().hex
    Runner.resource_mgr.add_sys_operation(
        SysOperationCard(id=sid, mode=OperationMode.LOCAL, work_config=LocalWorkConfig(shell_allowlist=[]))
    )
    shell = BashTool(Runner.resource_mgr.get_sys_operation(sid))
    rt = ToolRuntime(
        sid,
        registry=ToolRegistry(lambda name: shell.card),
        steering=NoticeQueue(),
        follow_up=NoticeQueue(),
        on_ready=lambda: None,
        workspace=tmp_path,
    )
    rt.turn_id = "A"
    try:
        invalid = await rt.execute(
            shell,
            {"command": "", "run_in_background": True},
            tool_call_id="denied",
            invoke=shell.invoke,
            hard_timeout=3,
            explicit_timeout=None,
        )
        assert not invalid.success and not rt.list_running_tasks() and not rt.steering.has_notices()
        script = tmp_path / "output.py"
        script.write_text(
            "import sys\nsys.stdout.write('x' * (11 * 1024 * 1024))\n"
            "sys.stderr.write('finished stderr')\nsys.exit(3)\n",
            encoding="utf-8",
        )
        reply = await rt.execute(
            shell,
            {"command": python_command(script), "run_in_background": True},
            tool_call_id="output",
            invoke=shell.invoke,
            hard_timeout=15,
            explicit_timeout=None,
        )
        task_id = reply.data["background_task_id"]
        rt.mark_receipt_written(task_id)
        result = await rt.wait(task_id, 15)
        assert result["status"] == "failed" and result["exit_code"] == 3
        assert len(result["excerpt"]) <= 4000 and result["excerpt"].endswith("finished stderr")
        output = (tmp_path / result["output_file"]).read_bytes()
        assert len(output) == 10 * 1024 * 1024 and output.endswith(b"[output truncated]\n")

        shell.card.background.max_output_bytes = 32
        shell.card.background.auto_background_after_ms = 3000
        script.write_text("print('q' * 200)", encoding="utf-8")
        foreground = await rt.execute(
            shell, {"command": python_command(script), "max_output_chars": 0}, tool_call_id="foreground",
            invoke=shell.invoke, hard_timeout=5, explicit_timeout=None,
        )
        assert foreground.success and "[output truncated]" in foreground.data["content"]
        assert "q" * 64 in foreground.data["content"] and "q" * 65 not in foreground.data["content"]
    finally:
        await rt.terminate_session()
        Runner.resource_mgr.remove_sys_operation(sys_operation_id=sid)
        await Runner.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["cancel_task", "cancel_round", "terminate"])
async def test_controls_while_foreground_tool_is_active(action):
    await Runner.start()
    agent = None
    slow, front, model = DelayedTool(), _BlockingTool(), MockLLMModel()
    model.set_responses(
        [
            create_tool_call_response("delayed", '{"background":true}', tool_call_id="bg"),
            create_tool_call_response("blocking_tool", "{}", tool_call_id="fg"),
            create_text_response("foreground finished"),
        ]
    )
    try:
        agent = create_deep_agent(model=_build_mock_model(model), tools=[slow, front], system_prompt="Test")
        wakes = []
        agent.set_background_turn_wakeup_callback(wakes.append)
        await agent.start(session=create_agent_session(session_id=uuid4().hex, card=agent.card))
        reader = await start_user(agent, "A")
        await asyncio.wait_for(front.entered.wait(), 10)
        task_id = agent.list_background_tasks()[0]["task_id"]
        if action == "cancel_task":
            assert await agent.cancel_background_task(task_id) == "cancelled"
            assert await agent.cancel_background_task(task_id) == "already_terminal"
            assert agent.active_round.work.request_id == "A" and not reader.done()
            front.gate.set()
        elif action == "cancel_round":
            assert await agent.cancel_round(reason="user stop")
            assert agent.list_background_tasks()[0]["task_id"] == task_id
            assert await agent.cancel_background_task(task_id) == "cancelled"
        else:
            await agent.stop()
        chunks = await asyncio.wait_for(reader, 10)
        assert not any(getattr(c, "type", "") == "background_tool_notification" for c in chunks)
        assert not wakes and not agent.list_background_tasks()
    finally:
        front.gate.set()
        slow.release.set()
        if agent is not None:
            await agent.stop()
        await Runner.stop()


@pytest.mark.asyncio
async def test_system_chain_reports_eighth_turn_then_real_input_resets_limit():
    await Runner.start()
    agent = None
    slow, model = DelayedTool(), MockLLMModel()
    replies = []
    for index in range(9):
        replies.extend(
            [
                create_tool_call_response("delayed", '{"background":true}', tool_call_id=f"call-{index}"),
                create_text_response(f"report-{index}"),
            ]
        )
    replies.extend(
        [
            create_tool_call_response("delayed", '{"background":true}', tool_call_id="new-user"),
            create_text_response("new request accepted"),
        ]
    )
    model.set_responses(replies)
    try:
        agent = create_deep_agent(
            model=_build_mock_model(model), tools=[slow], system_prompt="Test", enable_task_loop=False
        )
        wakes = asyncio.Queue()
        agent.set_background_turn_wakeup_callback(wakes.put_nowait)
        sid = uuid4().hex
        await agent.start(session=create_agent_session(session_id=sid, card=agent.card))
        await asyncio.wait_for(await start_user(agent, "A"), 10)
        slow.release.set()
        system_ids = set()
        for _ in range(8):
            assert await asyncio.wait_for(wakes.get(), 10) == sid
            chunks = await asyncio.wait_for(consume(await agent.attach_output()), 10)
            notices = [c.payload for c in chunks if getattr(c, "type", "") == "background_tool_notification"]
            assert len(notices) == 1
            system_ids.add(notices[0]["request_id"])
        assert len(system_ids) == 8 and slow.calls == 8 and wakes.empty()
        assert any("system turn limit" in str(m.content) for m in model.call_history[-1])
        slow.release.clear()
        await asyncio.wait_for(await start_user(agent, "B"), 10)
        assert slow.calls == 9 and len(agent.list_background_tasks()) == 1
    finally:
        slow.release.set()
        if agent is not None:
            await agent.stop()
        await Runner.stop()


@pytest.mark.asyncio
async def test_pending_control_and_queued_user_precede_one_coalesced_system_round():
    await Runner.start()
    agent = None
    slow, model = DelayedTool(), MockLLMModel()
    model.set_responses(
        [
            create_tool_call_response("delayed", '{"background":true}', tool_call_id="one"),
            create_tool_call_response("delayed", '{"background":true}', tool_call_id="two"),
            create_text_response("A ended"),
            create_text_response("B answered"),
            create_text_response("both jobs reported"),
        ]
    )
    try:
        agent = create_deep_agent(model=_build_mock_model(model), tools=[slow], system_prompt="Test")
        wakes, states = asyncio.Queue(), asyncio.Queue()
        agent.set_background_turn_wakeup_callback(wakes.put_nowait)
        agent.set_background_task_state_callback(states.put_nowait)
        sid = uuid4().hex
        session = create_agent_session(session_id=sid, card=agent.card)
        await agent.start(session=session)
        await asyncio.wait_for(await start_user(agent, "A"), 10)
        session.update_state({INTERRUPTION_KEY: {"pending": True}})
        slow.release.set()
        async with asyncio.timeout(5):
            while (await states.get())["status"] != "completed":
                pass
            assert (await states.get())["status"] == "completed"
        await asyncio.sleep(0)
        assert wakes.empty() and model.call_count == 3
        session.update_state({INTERRUPTION_KEY: None})
        await agent.send_input(SendInputRequest(request_id="B", inputs={"query": "user B"}))
        chunks = await asyncio.wait_for(consume(await agent.attach_output()), 10)
        assert not any(getattr(c, "type", "") == "background_tool_notification" for c in chunks)
        assert model.call_count == 4
        assert await asyncio.wait_for(wakes.get(), 5) == sid
        chunks = await asyncio.wait_for(consume(await agent.attach_output()), 10)
        notices = [c.payload for c in chunks if getattr(c, "type", "") == "background_tool_notification"]
        assert len(notices) == 1 and len(notices[0]["background_task_ids"]) == 2
        assert notices[0]["origin_request_ids"] == ["A"] and model.call_count == 5
    finally:
        slow.release.set()
        if agent is not None:
            await agent.stop()
        await Runner.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("written", [False, True])
async def test_receipt_context_failure_reconciles_or_rolls_back(monkeypatch, written):
    original = SessionModelContext.add_messages
    faulted = asyncio.Event()

    async def write(context, messages, **kwargs):
        if getattr(messages, "metadata", {}).get("background_pending") and not faulted.is_set():
            faulted.set()
            if written:
                await original(context, messages, **kwargs)
            raise OSError("receipt commit failed")
        return await original(context, messages, **kwargs)

    monkeypatch.setattr(SessionModelContext, "add_messages", write)
    await Runner.start()
    agent = None
    slow, model = DelayedTool(), MockLLMModel()
    model.set_responses(
        [create_tool_call_response("delayed", '{"background":true}', tool_call_id="bg"), create_text_response("done")]
    )
    try:
        agent = create_deep_agent(model=_build_mock_model(model), tools=[slow], system_prompt="Test")
        wakes, states = asyncio.Queue(), asyncio.Queue()
        agent.set_background_turn_wakeup_callback(wakes.put_nowait)
        agent.set_background_task_state_callback(states.put_nowait)
        sid = uuid4().hex
        await agent.start(session=create_agent_session(session_id=sid, card=agent.card))
        await asyncio.wait_for(await start_user(agent, "A"), 10)
        assert faulted.is_set() and (await states.get())["status"] == "running"
        assert bool(agent.list_background_tasks()) == written
        slow.release.set()
        terminal = await asyncio.wait_for(states.get(), 5)
        if written:
            assert terminal["status"] == "completed" and await asyncio.wait_for(wakes.get(), 5) == sid
            chunks = await asyncio.wait_for(consume(await agent.attach_output()), 10)
            assert sum(getattr(c, "type", "") == "background_tool_notification" for c in chunks) == 1
        else:
            assert terminal["status"] == "cancelled" and wakes.empty()
    finally:
        slow.release.set()
        if agent is not None:
            await agent.stop()
        await Runner.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("lost_write_ack", ["receipt", "notification", "notification_read_outage"])
async def test_idle_report_recovers_after_committed_append_raises(monkeypatch, lost_write_ack):
    """The user sends A once. Recovery must submit C once with its original notification."""
    slow, model = DelayedTool(), MockLLMModel()
    responses = [create_tool_call_response("delayed", '{"background":true}', tool_call_id="job")]
    if lost_write_ack.startswith("notification"):
        responses.append(create_text_response("A returned"))
    model.set_responses([*responses, create_text_response("report from C")])
    original_add = SessionModelContext.add_messages
    original_read = SessionModelContext.get_messages
    unreadable = set()
    appended = []
    failed_reads = 0

    async def write(context, message, **kwargs):
        result = await original_add(context, message, **kwargs)
        meta = getattr(message, "metadata", {})
        if meta.get("message_origin") == "background_tool_notification":
            appended.append(message)
            if lost_write_ack.startswith("notification"):
                if lost_write_ack == "notification_read_outage":
                    unreadable.add(id(context))
                raise OSError("lost notification acknowledgement")
        if lost_write_ack == "receipt" and meta.get("background_pending"):
            unreadable.add(id(context))
            raise OSError("lost receipt acknowledgement")
        return result

    def read(context, *args, **kwargs):
        nonlocal failed_reads
        if id(context) in unreadable:
            failed_reads += 1
            if lost_write_ack == "notification_read_outage" and failed_reads == 2:
                unreadable.discard(id(context))
            raise OSError("receipt store temporarily unavailable")
        return original_read(context, *args, **kwargs)

    monkeypatch.setattr(SessionModelContext, "add_messages", write)
    monkeypatch.setattr(SessionModelContext, "get_messages", read)
    await Runner.start()
    agent = create_deep_agent(
        model=_build_mock_model(model), tools=[slow], system_prompt="Test", enable_task_loop=False
    )
    wake = asyncio.Queue()
    agent.set_background_turn_wakeup_callback(wake.put_nowait, require_request_id=True)
    try:
        sid = uuid4().hex
        await agent.start(session=create_agent_session(session_id=sid, card=agent.card))
        await asyncio.wait_for(await start_user(agent, "A"), 10)
        before = model.call_count
        slow.release.set()
        unreadable.clear()
        assert await asyncio.wait_for(wake.get(), 5) == sid
        frames = await asyncio.wait_for(consume(await agent.attach_output(background_request_id="C")), 10)
        assert len(appended) == 1 and model.call_count == before + 1 and slow.calls == 1
        if lost_write_ack == "notification_read_outage":
            assert failed_reads == 2
        assert [c.payload["request_id"] for c in frames if getattr(c, "type", "") == "background_tool_notification"] == ["C"]
    finally:
        await agent.stop()
        await Runner.stop()


@pytest.mark.asyncio
async def test_rejected_timeout_cannot_deliver_ready_notification_in_foreground(monkeypatch):
    slow, model = DelayedTool(), MockLLMModel()
    slow.card.background.auto_background_after_ms = 100
    model.set_responses([
        create_tool_call_response("delayed", '{"background":true}', tool_call_id="original"),
        create_tool_call_response("delayed", '{"timeout":0}', tool_call_id="denied"),
        create_text_response("A complete"),
        create_text_response("C report"),
    ])
    await Runner.start()
    agent = create_deep_agent(
        model=_build_mock_model(model), tools=[slow], system_prompt="Test", enable_task_loop=False
    )
    wake = asyncio.Queue()
    agent.set_background_turn_wakeup_callback(wake.put_nowait, require_request_id=True)
    original_stream = model.stream

    async def stream(*args, **kwargs):
        if model.call_count == 1:
            slow.release.set()
            async with asyncio.timeout(5):
                while not agent._background_runtime.steering.has_notices():
                    await asyncio.sleep(0)
        async for part in original_stream(*args, **kwargs):
            yield part

    monkeypatch.setattr(model, "stream", stream)
    try:
        await agent.start(session=create_agent_session(session_id=uuid4().hex, card=agent.card))
        frames = await asyncio.wait_for(await start_user(agent, "A"), 8)
        assert not any(getattr(c, "type", "") == "background_tool_notification" for c in frames)
        assert any("Hard timeout" in str(m.content) for m in model.call_history[-1] if getattr(m, "tool_call_id", "") == "denied")
        await asyncio.wait_for(wake.get(), 5)
        report = await asyncio.wait_for(consume(await agent.attach_output(background_request_id="C")), 8)
        assert [c.payload["request_id"] for c in report if getattr(c, "type", "") == "background_tool_notification"] == ["C"]
        assert slow.calls == 1
    finally:
        slow.release.set()
        await agent.stop()
        await Runner.stop()


@pytest.mark.asyncio
async def test_late_interrupt_defers_system_claim_without_resuming_card(monkeypatch):
    slow, model = DelayedTool(), MockLLMModel()
    model.set_responses([
        create_tool_call_response("delayed", '{"background":true}', tool_call_id="bg"),
        create_text_response("A done"),
        create_text_response("C done"),
    ])
    await Runner.start()
    agent = create_deep_agent(
        model=_build_mock_model(model), tools=[slow], system_prompt="Test", enable_task_loop=False
    )
    wake = asyncio.Queue()
    agent.set_background_turn_wakeup_callback(wake.put_nowait, require_request_id=True)
    try:
        await agent.start(session=create_agent_session(session_id=uuid4().hex, card=agent.card))
        await asyncio.wait_for(await start_user(agent, "A"), 8)
        slow.release.set()
        await asyncio.wait_for(wake.get(), 5)
        with monkeypatch.context() as patcher:
            patcher.setattr(agent.react_agent, "_load_interruption_state", lambda session: object())
            frames = await asyncio.wait_for(consume(await agent.attach_output(background_request_id="C")), 8)
        assert any(getattr(c, "type", None) == "background_turn_deferred" for c in frames)
        assert model.call_count == 2 and agent._background_runtime.system_depth == 0
        await asyncio.wait_for(wake.get(), 5)
        frames = await asyncio.wait_for(consume(await agent.attach_output(background_request_id="C")), 8)
        assert sum(getattr(c, "type", None) == "background_tool_notification" for c in frames) == 1
        assert slow.calls == 1 and model.call_count == 3
    finally:
        slow.release.set()
        await agent.stop()
        await Runner.stop()


@pytest.mark.asyncio
async def test_round_finalization_error_releases_session_for_next_input(monkeypatch):
    await Runner.start()
    model = MockLLMModel()
    model.set_responses([create_text_response("first"), create_text_response("second")])
    agent = create_deep_agent(model=_build_mock_model(model), system_prompt="Test", enable_task_loop=False)
    original = ToolRuntime.end_turn

    async def end_turn(runtime, turn_id):
        await original(runtime, turn_id)
        if turn_id == "A":
            raise OSError("injected end_turn failure")

    monkeypatch.setattr(ToolRuntime, "end_turn", end_turn)
    try:
        agent.set_background_turn_wakeup_callback(lambda sid: None)
        await agent.start(session=create_agent_session(session_id="bg-" + uuid4().hex, card=agent.card))
        for rid in ("A", "B"):
            await asyncio.wait_for(await start_user(agent, rid), 5)
        assert agent.active_round is None
        assert model.call_count == 2
    finally:
        await agent.stop()
        await Runner.stop()
