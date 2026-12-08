# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Model-boundary regressions for session-owned background notices."""

import asyncio
import json
import os
import shlex
import subprocess
import sys

import pytest

from openjiuwen.core.foundation.tool.registry import ToolRegistry
from openjiuwen.core.foundation.tool.runtime import ToolRuntime, ToolTaskCompleted
from openjiuwen.core.session.agent import create_agent_session
from openjiuwen.core.single_agent.background_notices import BACKGROUND_NOTICE_ID, BackgroundNoticeArbiter
from openjiuwen.core.sys_operation import OperationMode, SysOperation, SysOperationCard
from openjiuwen.harness.tools.shell.bash._tool import BashTool
from tests.unit_tests.fixtures.mock_llm import MockLLMModel, create_text_response, create_tool_call_response
from tests.unit_tests.fixtures.step_resume_agent import make_step_agent


@pytest.mark.asyncio
async def test_receipt_and_steer_precede_completion_in_model_request(monkeypatch, tmp_path):
    agent = make_step_agent("notice-test", enable_iteration_checkpoint=False)
    session = create_agent_session(session_id="notice-session", card=agent.card)
    registry = agent.ability_manager.tool_registry
    runtime = ToolRuntime(registry)
    notices = BackgroundNoticeArbiter(session.get_session_id(), runtime)
    agent.ability_manager.attach_tool_runtime(runtime)
    agent.background_notices = notices
    notices.begin_turn("turn-A")
    operation = SysOperation(SysOperationCard(id="notice-operation", mode=OperationMode.LOCAL))
    tool = BashTool(operation)
    agent.ability_manager.add_ability(tool.card, tool)
    published = asyncio.Event()
    steering = asyncio.Queue()

    def publish(event):
        assert notices.publish(event)
        published.set()

    runtime.set_task_completed_callback(publish)
    (tmp_path / "job.py").write_text(
        "from pathlib import Path\nimport time\n"
        "while not Path('release').exists(): time.sleep(0.02)\nprint('done-output')\n",
        encoding="utf-8",
    )
    command = [sys.executable, "job.py"]
    llm = MockLLMModel()
    llm.set_responses([
        create_tool_call_response(tool.card.name, json.dumps({
            "command": subprocess.list2cmdline(command) if os.name == "nt" else shlex.join(command),
            "workdir": str(tmp_path), "shell_type": "cmd" if os.name == "nt" else "sh",
            "run_in_background": True, "timeout": 10,
        })),
        create_text_response("An answer is being generated."),
        create_text_response("The background job finished."),
    ])
    original = llm.invoke

    async def model(messages, **kwargs):
        if llm.call_count == 0:
            steering.put_nowait("steer before the notice")
        if llm.call_count == 1:
            assert not published.is_set()
            (tmp_path / "release").touch()
            await asyncio.wait_for(published.wait(), 5)
        if llm.call_count == 2:
            assert "done-output" in str(messages)
        return await original(messages, **kwargs)

    # A steer enters before the second request; the notice arrives inside it
    # and must independently force the third, no-tool request.
    monkeypatch.setattr(llm, "invoke", model)
    monkeypatch.setattr(agent, "_get_llm", lambda: llm)
    try:
        result = await agent.invoke({"query": "Run a job", "_steering_queue": steering}, session=session)
        assert "finished" in result["output"]
        assert len(llm.call_history) == 3
        assert "started background job" in str(llm.call_history[1])
        assert "[STEERING] steer before the notice" in str(llm.call_history[1])
        assert "<system-reminder>" not in str(llm.call_history[1])
        assert "<system-reminder>" in str(llm.call_history[2])
        assert not notices.has_pending()
    finally:
        await runtime.terminate_session(session.get_session_id())
        agent.ability_manager.remove_ability(tool.card.name)


@pytest.mark.asyncio
@pytest.mark.parametrize("write_then_fail", [False, True])
async def test_reconcile_uncertain_notice_write_without_duplicate(write_then_fail):
    arbiter = BackgroundNoticeArbiter("s", ToolRuntime(ToolRegistry()))
    event = ToolTaskCompleted("bg_a", "s", 0, "bash", "call-a", "turn-A", "label",
                              "completed", 0, None, "</system-reminder>", False)
    assert arbiter.publish(event) and not arbiter.publish(event)
    turn = arbiter.begin_turn("turn-B")

    class Context:
        messages = []
        fail = True

        def get_messages(self):
            return self.messages

        async def add_messages(self, message):
            if not self.fail or write_then_fail:
                self.messages.append(message)
            if self.fail:
                raise RuntimeError("write failed")

    context = Context()
    with pytest.raises(RuntimeError, match="write failed"):
        await arbiter.inject(context, turn)
    arbiter.end_turn(turn)
    context.fail = False
    await arbiter.inject(context, arbiter.begin_turn("turn-C"))
    [message] = context.get_messages()
    assert message.metadata[BACKGROUND_NOTICE_ID] == "notice:bg_a"
    assert message.metadata["origin_turn_ids"] == ["turn-A"]
    assert "&lt;/system-reminder&gt;" in message.content
    assert not arbiter.has_pending()
