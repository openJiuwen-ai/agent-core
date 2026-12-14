# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import asyncio
from types import SimpleNamespace

import pytest

from openjiuwen.core.foundation.llm.model_clients.base_model_client import BaseModelClient
from openjiuwen.core.foundation.tool import Tool, ToolBackgroundConfig, ToolCard
from openjiuwen.core.foundation.tool.background_notice import NoticeQueue
from openjiuwen.core.foundation.tool.background_output import current_execution
from openjiuwen.core.foundation.tool.schema import ToolOutput
from openjiuwen.core.foundation.tool.tool_runtime import BackgroundReceipt, ToolRegistry, ToolRuntime


class Probe(Tool):
    def __init__(self, window_ms=None):
        super().__init__(
            ToolCard(
                name="probe",
                background=ToolBackgroundConfig(
                    allow_background=True, auto_background_after_ms=window_ms, max_output_bytes=50, excerpt_max_chars=12
                ),
            )
        )
        self.calls = 0
        self.gate = asyncio.Event()

    async def invoke(self, inputs, **kwargs):
        assert "run_in_background" not in inputs
        self.calls += 1
        await self.gate.wait()
        return ToolOutput(success=True, data={"content": "x" * 100})

    async def stream(self, inputs, **kwargs):
        yield await self.invoke(inputs, **kwargs)


def runtime_for(tool, root=None, **options):
    runtime = ToolRuntime(
        "s",
        registry=ToolRegistry(lambda name: tool.card),
        steering=NoticeQueue(),
        follow_up=NoticeQueue(),
        workspace=root,
        on_ready=lambda: None,
        **options,
    )
    runtime.turn_id = "A"
    return runtime


@pytest.mark.asyncio
async def test_explicit_call_reserves_before_start_and_abort_wins_handoff_race():
    tool = Probe()
    tool.requires_shell_start = True
    rt = runtime_for(tool, max_running=1)
    entered, allow_launch = asyncio.Event(), asyncio.Event()
    launches = []

    async def launch(inputs):
        entered.set()
        await allow_launch.wait()
        launches.append(1)
        capture = current_execution.get()
        capture.started.set()
        await capture.ownership_decided.wait()
        return ToolOutput(success=True)

    async def request(call_id):
        return await rt.execute(
            tool, {"background": True}, tool_call_id=call_id, invoke=launch, hard_timeout=3, explicit_timeout=None
        )

    pending = asyncio.create_task(request("first"))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        second = await request("second")
        assert not second.success and "limit" in second.error and not launches
        await rt.abort_turn("A")
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert not launches and not rt.list_running_tasks()
        rt.begin_turn("B", "execution-B", ())
        allow_launch.set()
        third = await request("third")
        assert isinstance(third, BackgroundReceipt) and launches == [1]
    finally:
        await rt.terminate_session()


async def call(runtime, tool, args, call_id="original", hard=2):
    return await runtime.execute(
        tool, args, tool_call_id=call_id, invoke=tool.invoke, hard_timeout=hard, explicit_timeout=args.get("timeout")
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("hard_timeout", [0.06, 2.0])
async def test_shell_launch_counts_against_hard_timeout_but_not_foreground_window(hard_timeout):
    tool = Probe(window_ms=100)
    tool.requires_shell_start = True
    runtime = runtime_for(tool)
    launches = 0

    async def delayed_launch(inputs):
        nonlocal launches
        await asyncio.sleep(0.22)
        launches += 1
        capture = current_execution.get()
        capture.started_at = asyncio.get_running_loop().time()
        capture.started.set()
        if capture.ownership_decided is not None:
            await capture.ownership_decided.wait()
        await asyncio.sleep(0)
        return ToolOutput(success=True, data={"content": "short command"})

    try:
        result = await runtime.execute(
            tool, {}, tool_call_id="launch", invoke=delayed_launch,
            hard_timeout=hard_timeout, explicit_timeout=None,
        )
        assert not isinstance(result, BackgroundReceipt)
        assert not runtime.list_running_tasks()
        if hard_timeout < 0.22:
            assert not result.success and "hard timeout" in result.error
            assert launches == 0
        else:
            assert result.success and result.data["content"] == "short command"
            assert launches == 1
    finally:
        await runtime.terminate_session()


@pytest.mark.asyncio
@pytest.mark.parametrize("args", [{"run_in_background": True}, {"run_in_background": False}, {}])
async def test_single_execution_and_dual_readiness(tmp_path, args):
    tool = Probe(window_ms=10)
    runtime = runtime_for(tool, tmp_path)
    try:
        receipt = await call(runtime, tool, args)
        assert isinstance(receipt, BackgroundReceipt)
        task_id = receipt.data["background_task_id"]
        tool.gate.set()
        terminal = await runtime.wait(task_id, 2)
        assert tool.calls == 1 and terminal["status"] == "completed"
        output = (tmp_path / receipt.data["output_file"]).read_bytes()
        assert len(output) == 50 and output.endswith(b"[output truncated]\n")
        assert terminal["excerpt"] == "x" * 12
        assert runtime.claim(runtime.steering) == ()
        runtime.mark_receipt_written(task_id)
        runtime.mark_receipt_written(task_id)
        runtime.steering.put_nowait("real user")
        await runtime.end_turn("A")
        assert runtime.steering.get_nowait() == "real user"
        notices = runtime.claim(runtime.follow_up)
        assert [n.task_id for n in notices] == [task_id]
        messages = []

        async def add(message, **kwargs):
            messages.append(message)
            raise RuntimeError("failed after append")

        context = SimpleNamespace(add_messages=add, get_messages=lambda: messages)
        delivered = await runtime.deliver(notices, runtime.follow_up, context)
        assert delivered is messages[0] and len(messages) == 1
        runtime.release(notices, runtime.follow_up)
        assert not runtime.follow_up.has_notices()
        assert messages[0].metadata["origin_request_ids"] == ["A"]
        assert messages[0].metadata["tool_call_id"] == "original"
    finally:
        await runtime.terminate_session()


@pytest.mark.asyncio
async def test_short_command_budget_limits_cancel_and_discard(tmp_path):
    tool = Probe(window_ms=100)
    runtime = runtime_for(tool, tmp_path, max_running=1)
    try:
        failed = await call(runtime, tool, {"timeout": 0.1})
        assert not failed.success and tool.calls == 0
        tool.gate.set()
        result = await call(runtime, tool, {"run_in_background": False})
        assert result.success and not isinstance(result, BackgroundReceipt)
        assert list(tmp_path.iterdir()) == []
        tool.gate.clear()
        pending = await call(runtime, tool, {"run_in_background": True})
        task_id = pending.data["background_task_id"]
        runtime.mark_receipt_written(task_id)
        full = await call(runtime, tool, {"run_in_background": True})
        assert not full.success
        assert (await runtime.wait(task_id, 0))["status"] == "running"
        await runtime.end_turn("A")
        assert len(runtime.list_running_tasks()) == 1
        assert await runtime.cancel_task(task_id) == "cancelled"
        assert await runtime.cancel_task(task_id) == "already_terminal"
        assert await runtime.cancel_task("other-session") == "not_found"
        assert not runtime.follow_up.has_notices()
        runtime.turn_id = "B"
        uncommitted = await call(runtime, tool, {"run_in_background": True})
        await runtime.end_turn("B")
        assert runtime.get_task(uncommitted.data["background_task_id"])["status"] == "cancelled"
        runtime.turn_id = "C"
        runtime.system_depth = 8
        assert not (await call(runtime, tool, {"run_in_background": True})).success
    finally:
        await runtime.terminate_session()


@pytest.mark.asyncio
async def test_timeout_and_write_failure_release_claim(tmp_path):
    tool = Probe()
    runtime = runtime_for(tool, tmp_path / "missing")
    try:
        receipt = await call(runtime, tool, {"run_in_background": True}, hard=0.02)
        task_id = receipt.data["background_task_id"]
        runtime.mark_receipt_written(task_id)
        terminal = await runtime.wait(task_id, 2)
        assert terminal["status"] == "timed_out" and terminal["output_file"] is None
        assert runtime.steering.empty() and runtime.steering.has_notices()

        async def fail(message, **kwargs):
            raise OSError("context unavailable")

        with pytest.raises(OSError):
            await runtime.deliver(
                runtime.claim(runtime.steering), runtime.steering, SimpleNamespace(add_messages=fail, get_messages=list)
            )
        assert runtime.steering.has_notices()
        await runtime.end_turn("A")
        assert len(runtime.claim(runtime.follow_up)) == 1
    finally:
        await runtime.terminate_session()


@pytest.mark.asyncio
async def test_eight_tasks_coalesce_in_sequence_and_ignore_stale_claims():
    tool = Probe()
    rt = runtime_for(tool)
    try:
        receipts = [await call(rt, tool, {"background": True}, str(i)) for i in range(8)]
        assert not (await call(rt, tool, {"background": True}, "ninth")).success
        ids = [r.data["background_task_id"] for r in receipts]
        for task_id in ids:
            rt.mark_receipt_written(task_id)
        tool.gate.set()
        await asyncio.gather(*(rt.wait(task_id, 2) for task_id in ids))
        old = rt.claim(rt.steering)
        rt.release(old, rt.steering)
        await rt.end_turn("A")
        new = rt.claim(rt.follow_up)
        rt.release(old, rt.steering)
        assert not rt.steering.has_notices() and new[0].claim_id != old[0].claim_id
        messages = []

        async def add(message, **kwargs):
            messages.append(message)

        context = SimpleNamespace(add_messages=add, get_messages=lambda: messages)
        assert await rt.deliver(old, rt.steering, context) is None
        assert await rt.deliver(new, rt.follow_up, context) is messages[0]
        assert len(messages) == 1 and messages[0].metadata["background_task_ids"] == ids
        provider_input = BaseModelClient._convert_messages_to_dict(messages)[0]
        assert (
            provider_input["role"] == "user"
            and "message_origin: background_tool_notification" in provider_input["content"]
        )
        assert all(f"tool_call_id: {i}" in provider_input["content"] for i in range(8))
    finally:
        await rt.terminate_session()


@pytest.mark.asyncio
async def test_ambiguous_context_write_reconciled_before_merged_retry():
    tool = Probe()
    tool.gate.set()
    rt = runtime_for(tool)
    messages = []
    try:

        async def ready(call_id):
            receipt = await call(rt, tool, {"background": True}, call_id)
            task_id = receipt.data["background_task_id"]
            rt.mark_receipt_written(task_id)
            await rt.wait(task_id, 2)
            return task_id

        first = await ready("one")

        async def bad_write(msg, **kwargs):
            messages.append(msg)
            raise OSError("unknown commit point")

        def bad_read():
            raise OSError("context temporarily unavailable")

        with pytest.raises(OSError):
            await rt.deliver(
                rt.claim(rt.steering), rt.steering, SimpleNamespace(add_messages=bad_write, get_messages=bad_read)
            )
        second = await ready("two")
        await rt.end_turn("A")

        async def good_write(msg, **kwargs):
            messages.append(msg)

        await rt.deliver(
            rt.claim(rt.follow_up),
            rt.follow_up,
            SimpleNamespace(add_messages=good_write, get_messages=lambda: messages),
        )
        assert [m.metadata["background_task_ids"] for m in messages] == [[first], [second]]
    finally:
        await rt.terminate_session()


@pytest.mark.asyncio
async def test_controlled_output_rejects_link_and_session_control_is_isolated(tmp_path):
    private, other = tmp_path / "session", tmp_path / "other"
    private.mkdir()
    other.mkdir()
    try:
        (private / ".outputs").symlink_to(other, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")
    tool = Probe()
    rt = runtime_for(tool, private)
    other_rt = runtime_for(tool, other)
    try:
        receipt = await call(rt, tool, {"background": True})
        task_id = receipt.data["background_task_id"]
        assert await other_rt.cancel_task(task_id) == "not_found" and other_rt.get_task(task_id) is None
        tool.gate.set()
        final = await rt.wait(task_id, 2)
        assert final["status"] == "completed" and final["output_file"] is None
        assert final["excerpt"] and list(other.iterdir()) == []
    finally:
        await rt.terminate_session()
        await other_rt.terminate_session()


@pytest.mark.asyncio
async def test_backend_gate_and_execution_context_survive_handoff(monkeypatch, tmp_path):
    from contextlib import asynccontextmanager

    from openjiuwen.core.foundation.tool.execution_context import bind_tool_execution_context, invoke_with_context
    from openjiuwen.core.sys_operation.cwd import get_cwd, init_cwd, set_cwd

    tool = Probe()
    rt = runtime_for(tool)
    original = get_cwd()
    try:
        monkeypatch.setattr(tool, "supports_background_execution", lambda: False)
        assert not (await call(rt, tool, {"background": True})).success and tool.calls == 0
        monkeypatch.setattr(tool, "supports_background_execution", lambda: True)
        init_cwd(str(tmp_path), workspace=str(tmp_path))
        entered, released, observed = asyncio.Event(), asyncio.Event(), []

        @asynccontextmanager
        async def guard(**identity):
            observed.append((identity["session"], identity["tool_call_id"], get_cwd()))
            entered.set()
            try:
                yield
            finally:
                observed.append(get_cwd())
                released.set()

        async def invoke(args):
            return await invoke_with_context(tool, args, session="s", tool_call_id="original", tool_name="probe")

        with bind_tool_execution_context(guard):
            receipt = await rt.execute(
                tool,
                {"background": True},
                invoke=invoke,
                tool_call_id="original",
                hard_timeout=3,
                explicit_timeout=None,
            )
        await asyncio.wait_for(entered.wait(), 2)
        set_cwd(str(tmp_path.parent))
        assert not released.is_set()
        tool.gate.set()
        assert (await rt.wait(receipt.data["background_task_id"], 2))["status"] == "completed"
        assert released.is_set() and observed == [("s", "original", str(tmp_path)), str(tmp_path)]
    finally:
        set_cwd(original)
        await rt.terminate_session()


@pytest.mark.asyncio
async def test_limited_claims_preserve_user_input_and_return_abandoned_claim_on_round_end():
    from openjiuwen.core.single_agent.rail.base import AgentCallbackContext

    tool = Probe()
    tool.gate.set()
    rt = runtime_for(tool)
    manager = SimpleNamespace(runtime_for_session=lambda _: rt)
    ctx = AgentCallbackContext(agent=SimpleNamespace(ability_manager=manager), session=SimpleNamespace())
    ctx.bind_steering_queue(rt.steering)
    ids = []
    try:
        for i in range(19):
            receipt = await call(rt, tool, {"background": True}, call_id=str(i))
            tid = receipt.data["background_task_id"]
            rt.mark_receipt_written(tid)
            await rt.wait(tid, 2)
            ids.append(tid)
        for prompt in ("first", "second"):
            ctx.push_steering(prompt)
        assert ctx.user_steering_pending_count() == 2 and ctx.has_pending_user_steering()
        assert ctx.drain_user_steering(1) == ["first"]
        first = ctx.claim_background_notices("steer", 2)
        assert [n.task_id for n in first.items] == ids[:2]
        await rt.end_turn("A")
        assert not ctx.commit_background_notices(first.claim_id)
        assert ctx.drain_steering() == ["second"]
        recovered = []
        while ctx.has_pending_background_notices():
            batch = ctx.claim_background_notices("follow_up", 4)
            assert 0 < len(batch.items) <= 4
            recovered.extend(n.task_id for n in ctx.commit_background_notices(batch.claim_id))
        assert recovered == ids
    finally:
        await rt.terminate_session()


def test_managed_foreground_spool_shares_quota_across_both_pipes():
    from openjiuwen.core.foundation.tool.background_output import ToolExecutionContext

    capture = ToolExecutionContext(8, 4)
    try:
        capture.append("stdout", b"abcdefghABCDEF")
        capture.append("stderr", b"123456789")
        assert capture.overflow_bytes == 8
        assert capture.foreground_bytes("stdout") == b"abcdefghABCDEF"
        assert capture.foreground_bytes("stderr") == b"12\n[output truncated]\n"
        capture.detach()
        capture.append("stdout", b"tail")
        assert not capture.overflow and capture.shell_text(tail=True).startswith("abcdefghABCDEFtail"[-16:])
    finally:
        capture.close_spools()
