# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Async control tools (list / output / cancel) over a fake harness runtime.

A minimal fake harness exposes a real :class:`AsyncToolRuntime`; the tools are
driven exactly as the factory wires them (``parent_agent`` + translator) so the
list rendering, blocking/non-blocking output retrieval, disk-spill read-back,
and cancel paths are verified without a live NativeHarness.
"""
from __future__ import annotations

import asyncio
from typing import Any

from openjiuwen.agent_teams.harness.async_tools import AsyncToolRuntime
from openjiuwen.agent_teams.tools.locales import make_translator
from openjiuwen.agent_teams.tools.tool_async import (
    AsyncTaskCancelTool,
    AsyncTaskOutputTool,
    AsyncTasksListTool,
)


async def _no_inject(text: str) -> None:
    """A no-op completion sink for tests that ignore injected text."""
    return None


class _FakeHarness:
    """Minimal harness exposing an ``async_tool_runtime`` for the control tools."""

    def __init__(self, runtime: AsyncToolRuntime) -> None:
        self.async_tool_runtime = runtime


def _runtime(**kwargs: Any) -> AsyncToolRuntime:
    return AsyncToolRuntime(inject=_no_inject, **kwargs)


def test_list_tool_renders_tasks():
    """list tool maps records to one dense line each."""
    t = make_translator("cn")

    async def _scenario() -> str:
        runtime = _runtime()

        async def _work() -> str:
            return "ok"

        runtime.launch("a", _work, tool_name="demo", description="da")
        while runtime.registry["a"].status == "running":
            await asyncio.sleep(0.005)
        tool = AsyncTasksListTool(_FakeHarness(runtime), t)
        return tool.render_for_llm(await tool.invoke({}))

    text = asyncio.run(_scenario())
    assert "task_id=a" in text
    assert "demo" in text


def test_list_tool_empty():
    """list tool renders an explicit empty marker."""
    t = make_translator("cn")
    tool = AsyncTasksListTool(_FakeHarness(_runtime()), t)
    out = asyncio.run(tool.invoke({}))
    assert tool.render_for_llm(out) == "No async tasks."


def test_list_tool_has_empty_object_schema():
    """list tool exposes a valid no-argument JSON schema."""
    t = make_translator("cn")
    tool = AsyncTasksListTool(_FakeHarness(_runtime()), t)
    assert tool.card.input_params == {
        "type": "object",
        "properties": {},
    }


def test_output_tool_requires_task_id():
    """Missing task_id fails fast with a field error."""
    t = make_translator("cn")
    tool = AsyncTaskOutputTool(_FakeHarness(_runtime()), t)
    out = asyncio.run(tool.invoke({"task_id": ""}))
    assert out.success is False
    assert "task_id" in out.error


def test_output_tool_unknown_task():
    """An unknown task id returns a not-found error."""
    t = make_translator("cn")
    tool = AsyncTaskOutputTool(_FakeHarness(_runtime()), t)
    out = asyncio.run(tool.invoke({"task_id": "ghost"}))
    assert out.success is False
    assert "not found" in out.error


def test_output_tool_returns_completed_result():
    """Non-blocking fetch of a finished task returns its in-memory result."""
    t = make_translator("cn")

    async def _scenario():
        runtime = _runtime()

        async def _work() -> str:
            return "the-answer"

        runtime.launch("a", _work, tool_name="demo", description="d")
        while runtime.registry["a"].status == "running":
            await asyncio.sleep(0.005)
        tool = AsyncTaskOutputTool(_FakeHarness(runtime), t)
        return await tool.invoke({"task_id": "a"})

    out = asyncio.run(_scenario())
    assert out.success is True
    assert out.data["status"] == "completed"
    assert out.data["result"] == "the-answer"


def test_output_tool_block_waits_for_completion():
    """block=true waits until the task completes, then returns its result."""
    t = make_translator("cn")

    async def _scenario():
        runtime = _runtime()
        gate = asyncio.Event()

        async def _gated() -> str:
            await gate.wait()
            return "late"

        runtime.launch("a", _gated, tool_name="demo", description="d")
        tool = AsyncTaskOutputTool(_FakeHarness(runtime), t)

        async def _release() -> None:
            await asyncio.sleep(0.02)
            gate.set()

        release_task = asyncio.create_task(_release())
        out = await tool.invoke({"task_id": "a", "block": True, "timeout": 2000})
        await release_task
        return out

    out = asyncio.run(_scenario())
    assert out.data["status"] == "completed"
    assert out.data["result"] == "late"


def test_output_tool_reads_spilled_file(tmp_path):
    """When the record has an output_file, the tool reads full text from disk."""
    t = make_translator("cn")

    async def _scenario():
        runtime = _runtime(output_dir_resolver=lambda: tmp_path, spill_threshold=100)

        async def _big() -> str:
            return "Q" * 1000

        runtime.launch("a", _big, tool_name="demo", description="d")
        while runtime.registry["a"].status == "running":
            await asyncio.sleep(0.005)
        await asyncio.sleep(0.005)
        tool = AsyncTaskOutputTool(_FakeHarness(runtime), t)
        return await tool.invoke({"task_id": "a"})

    out = asyncio.run(_scenario())
    assert out.success is True
    assert out.data["result"] == "Q" * 1000


def test_cancel_tool():
    """cancel tool stops a running task; unknown id returns a not-found error."""
    t = make_translator("cn")

    async def _scenario():
        runtime = _runtime()
        started = asyncio.Event()

        async def _slow() -> None:
            started.set()
            await asyncio.sleep(10)

        runtime.launch("a", _slow, tool_name="demo", description="d")
        await started.wait()
        tool = AsyncTaskCancelTool(_FakeHarness(runtime), t)
        ok = await tool.invoke({"task_id": "a"})
        missing = await tool.invoke({"task_id": "ghost"})
        await asyncio.sleep(0.01)
        return runtime, ok, missing

    runtime, ok, missing = asyncio.run(_scenario())
    assert ok.success is True
    assert missing.success is False
    assert runtime.get("a").status == "error"


def test_cancel_tool_routes_swarmflow_through_controller_and_stays_silent():
    """Regression (#8742): async_task_cancel on a swarmflow task goes through BackgroundTaskController.

    Verifies the full chain:
    - abort_event is set with reason='cancel'
    - backend.abort_sessions() is awaited (no leaked avatar sessions)
    - WORKFLOW_STOPPED is published before invoke() returns (unblocks Monitor/idle guard)
    - no completion/failure text is injected back into the caller
    - record settles on status='error', error='cancelled'
    """
    from unittest.mock import patch

    from openjiuwen.agent_teams.runtime.background_task_controller import BackgroundTaskController
    from openjiuwen.agent_teams.workflow.engine.progress import ProgressKind
    from openjiuwen.agent_teams.workflow.tool_swarmflow import SwarmflowTool

    t = make_translator("cn")
    injected: list[str] = []
    published: list[Any] = []

    async def _capture_inject(text: str) -> None:
        injected.append(text)

    class _Messager:
        async def publish(self, topic_id: str, message: Any) -> None:
            published.append((topic_id, message))

    class _Backend:
        def __init__(self) -> None:
            self.aborted = False

        async def abort_sessions(self) -> None:
            self.aborted = True

    class _Host:
        model = "fake-model"

        def __init__(self, runtime: AsyncToolRuntime, controller: BackgroundTaskController) -> None:
            self.async_tool_runtime = runtime
            self.background_task_controller = controller

    async def _scenario():
        runtime = AsyncToolRuntime(inject=_capture_inject)
        controller = BackgroundTaskController()
        host = _Host(runtime, controller)
        messager = _Messager()
        backend = _Backend()
        started = asyncio.Event()

        tool = object.__new__(SwarmflowTool)
        tool._parent_agent = host
        tool._messager = messager
        tool._team_name = "team-test"
        tool._language = "cn"
        tool._model_resolver = None
        tool._worker_base_spec = None
        tool._human_base_spec = None
        tool._budget = None
        tool._governor = None
        tool._team_backend = None

        async def _fake_run_swarmflow(script_path, *, on_backend_ready=None, **kwargs):
            if on_backend_ready is not None:
                on_backend_ready(backend)
            started.set()
            await asyncio.sleep(3600)

        inputs = {
            "_run_id": "wf_cancel_test",
            "_agent_gate": None,
            "_workflow_ticket": None,
            "_completion_ctx": {},
            "script_path": "/tmp/flow.py",
        }
        with patch("openjiuwen.agent_teams.workflow.runner.run_swarmflow", side_effect=_fake_run_swarmflow):
            runtime.launch(
                "w_task_cancel",
                lambda: tool.run_background("w_task_cancel", inputs),
                tool_name="swarmflow",
                description="swarmflow: /tmp/flow.py",
                format_failed=lambda error: f"FAILED:{error}",
            )
            await started.wait()

            cancel_tool = AsyncTaskCancelTool(host, t)
            out = await cancel_tool.invoke({"task_id": "w_task_cancel"})
            # Event must already be delivered before cancel_tool.invoke() returned.
            kinds_at_return = [m.payload["kind"] for _, m in published]
            await asyncio.sleep(0)
            return out, runtime, controller, backend, kinds_at_return

    out, runtime, controller, backend, kinds_at_return = asyncio.run(_scenario())
    assert out.success is True
    assert out.data == {"task_id": "w_task_cancel", "status": "cancelled"}
    assert backend.aborted is True
    assert ProgressKind.WORKFLOW_STOPPED in kinds_at_return
    assert injected == []
    rec = runtime.get("w_task_cancel")
    assert rec is not None
    assert rec.status == "error"
    assert rec.error == "cancelled"
    assert controller._active == {}
    assert controller._paused == {}


def test_cancel_tool_falls_back_to_runtime_for_non_controller_tasks():
    """With a controller attached, non-swarmflow tasks still cancel via async_tool_runtime."""
    from openjiuwen.agent_teams.runtime.background_task_controller import BackgroundTaskController

    t = make_translator("cn")

    class _HostWithController(_FakeHarness):
        def __init__(self, runtime: AsyncToolRuntime, controller: BackgroundTaskController) -> None:
            super().__init__(runtime)
            self.background_task_controller = controller

    async def _scenario():
        runtime = _runtime()
        controller = BackgroundTaskController()
        started = asyncio.Event()

        async def _slow() -> None:
            started.set()
            await asyncio.sleep(10)

        runtime.launch("plain_1", _slow, tool_name="demo", description="plain")
        await started.wait()
        tool = AsyncTaskCancelTool(_HostWithController(runtime, controller), t)
        out = await tool.invoke({"task_id": "plain_1"})
        await asyncio.sleep(0.01)
        return runtime, out

    runtime, out = asyncio.run(_scenario())
    assert out.success is True
    assert runtime.get("plain_1").status == "error"
    assert runtime.get("plain_1").error == "cancelled"


def test_cancel_tool_drops_paused_swarmflow_ticket_so_resume_cannot_revive():
    """async_task_cancel on a paused swarmflow drops its _paused ticket and announces stopped."""
    from unittest.mock import patch

    from openjiuwen.agent_teams.runtime.background_task_controller import BackgroundTaskController
    from openjiuwen.agent_teams.workflow.engine.progress import ProgressKind
    from openjiuwen.agent_teams.workflow.tool_swarmflow import SwarmflowTool

    t = make_translator("cn")
    published: list[Any] = []

    class _Messager:
        async def publish(self, topic_id: str, message: Any) -> None:
            published.append((topic_id, message))

    class _Backend:
        async def abort_sessions(self) -> None:
            return None

    class _Host:
        model = "fake-model"

        def __init__(self, runtime: AsyncToolRuntime, controller: BackgroundTaskController) -> None:
            self.async_tool_runtime = runtime
            self.background_task_controller = controller

    async def _scenario():
        runtime = AsyncToolRuntime(inject=_no_inject)
        controller = BackgroundTaskController()
        host = _Host(runtime, controller)
        messager = _Messager()
        backend = _Backend()
        started = asyncio.Event()

        tool = object.__new__(SwarmflowTool)
        tool._parent_agent = host
        tool._messager = messager
        tool._team_name = "team-test"
        tool._language = "cn"
        tool._model_resolver = None
        tool._worker_base_spec = None
        tool._human_base_spec = None
        tool._budget = None
        tool._governor = None
        tool._team_backend = None

        async def _fake_run_swarmflow(script_path, *, on_backend_ready=None, **kwargs):
            if on_backend_ready is not None:
                on_backend_ready(backend)
            started.set()
            await asyncio.sleep(3600)

        inputs = {
            "_run_id": "wf_paused_cancel",
            "_agent_gate": None,
            "_workflow_ticket": None,
            "_completion_ctx": {},
            "script_path": "/tmp/flow.py",
        }
        with patch("openjiuwen.agent_teams.workflow.runner.run_swarmflow", side_effect=_fake_run_swarmflow):
            runtime.launch(
                "w_task_paused",
                lambda: tool.run_background("w_task_paused", inputs),
                tool_name="swarmflow",
                description="swarmflow: /tmp/flow.py",
            )
            await started.wait()
            assert await controller.pause("wf_paused_cancel") is True
            assert controller.is_paused("wf_paused_cancel") is True

            cancel_tool = AsyncTaskCancelTool(host, t)
            out = await cancel_tool.invoke({"task_id": "w_task_paused"})
            resumed_single = await controller.resume("wf_paused_cancel")
            resumed_all = await controller.resume(None)
            kinds = [m.payload["kind"] for _, m in published]
            return out, controller, resumed_single, resumed_all, kinds

    out, controller, resumed_single, resumed_all, kinds = asyncio.run(_scenario())
    assert out.success is True
    assert controller.is_paused("wf_paused_cancel") is False
    assert resumed_single is False
    assert resumed_all is False
    assert ProgressKind.WORKFLOW_PAUSED in kinds
    assert ProgressKind.WORKFLOW_STOPPED in kinds
