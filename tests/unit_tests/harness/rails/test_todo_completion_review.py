# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Regression tests for end-of-response todo reconciliation."""
import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from openjiuwen.core.foundation.llm import AssistantMessage, SystemMessage, ToolCall, ToolMessage, UserMessage
from openjiuwen.core.foundation.tool.schema import ToolOutput
from openjiuwen.core.single_agent.rail.base import (
    AgentCallbackContext, ModelCallInputs, RunKind, ToolCallInputs,
)
from openjiuwen.harness.prompts.prompt_attachment_manager import PROMPT_ATTACHMENT_HISTORY_METADATA_KEY
from openjiuwen.harness.rails.task_planning_rail import TaskPlanningRail
from openjiuwen.harness.schema.state import TurnState
from tests.unit_tests.fixtures.mock_llm import create_tool_call_response

pytestmark = pytest.mark.asyncio

_RECEIPT = "Created report.pdf successfully"
_OLD = {"id": "old", "status": "pending", "content": "Previous request"}
_NEW = {"id": "new", "status": "pending", "content": "Create report"}


async def _turn(*, kind=RunKind.NORMAL, written=True, result=_RECEIPT, metadata=None, step=1):
    rail = TaskPlanningRail()
    tool = SimpleNamespace(load_snapshot=AsyncMock(), load_todos=AsyncMock(return_value=[]))
    rail.tools = [tool]
    model = SimpleNamespace(model_client_config=SimpleNamespace(client_id="test"), invoke=AsyncMock())
    agent = SimpleNamespace(
        _llm=model, prompt_attachment_manager=AsyncMock(), ability_manager=SimpleNamespace(execute=AsyncMock()),
    )
    ctx = AgentCallbackContext(
        agent=agent, session=SimpleNamespace(get_session_id=lambda: "session"),
        extra={"_turn_state": TurnState(turn_id="turn", step_index=step), "run_kind": kind},
        inputs=ModelCallInputs(),
    )
    tool.load_snapshot.return_value = {"revision": "initial", "todos": [_OLD]}
    await rail.before_model_call(ctx)
    snapshot = {"revision": "current", "todos": [_OLD, _NEW]}
    tool.load_snapshot.return_value = snapshot
    if written:
        ctx.inputs = ToolCallInputs(tool_name="todo_write", tool_result=snapshot)
        await rail.after_tool_call(ctx)
    message = ToolMessage(tool_call_id="call-1", content=_RECEIPT, metadata=metadata or {})
    ctx.inputs = ToolCallInputs(
        tool_name="create_report", tool_result=result, tool_msg=message,
        tool_call=ToolCall(id="call-1", type="function", name="create_report", arguments="{}"),
    )
    await rail.after_tool_call(ctx)
    ctx.inputs = ModelCallInputs(
        messages=[message], tools=[SimpleNamespace(name="todo_write")],
        response=AssistantMessage(content="Created report.", finish_reason="stop"),
    )
    model.invoke.return_value = AssistantMessage(content="true")
    return rail, ctx


@pytest.mark.parametrize("kind", [RunKind.NORMAL, RunKind.GOAL])
async def test_review_only_completes_current_turn_todos_once(kind):
    rail, ctx = await _turn(kind=kind)
    original = ctx.inputs.response
    ctx.inputs.messages[:0] = [
        UserMessage(content="Old query"),
        AssistantMessage(content="Old answer"),
        UserMessage(content="Create report"),
        UserMessage(content="Internal attachment", metadata={PROMPT_ATTACHMENT_HISTORY_METADATA_KEY: True}),
        SystemMessage(content="System instructions"),
        AssistantMessage(content="Creating report", reasoning_content="Hidden reasoning"),
    ]
    original_messages = deepcopy(ctx.inputs.messages)
    await rail.after_model_call(ctx)
    await rail.after_model_call(ctx)

    assert ctx.inputs.messages == original_messages
    ctx.agent.prompt_attachment_manager.add_section.assert_awaited_once()
    ctx.agent._llm.invoke.assert_awaited_once()
    request = ctx.agent._llm.invoke.await_args
    assert request.kwargs == {"tools": []}
    messages = request.args[0]
    assert len(messages) == 2
    assert isinstance(messages[0], SystemMessage)
    assert isinstance(messages[1], UserMessage)
    payload = json.loads(messages[1].content)
    assert payload["todos"] == [_OLD, _NEW]
    assert payload["review_ids"] == ["new"]
    assert payload["history"] == [
        {"role": "user", "content": "Create report"},
        {"role": "assistant", "content": "Creating report"},
    ]
    ctx.agent.ability_manager.execute.assert_awaited_once()
    kwargs = ctx.agent.ability_manager.execute.await_args.kwargs
    assert kwargs["ctx"] is not ctx
    assert kwargs["tool_call"].name == "todo_write"
    assert json.loads(kwargs["tool_call"].arguments) == {
        "revision": "current", "todos": [_OLD, {**_NEW, "status": "completed"}],
    }
    assert ctx.inputs.response is original


@pytest.mark.parametrize("options", [
    {"written": False}, {"step": 4}, {"kind": RunKind.CRON}, {"kind": RunKind.HEARTBEAT},
    {"result": ToolOutput(success=False, error="write failed")}, {"result": {"exit_code": 1}},
    {"result": {"error": "write failed"}}, {"result": {"success": False}}, {"result": {"ok": False}},
    {"result": {"isError": True}},
    {"result": {"result": "report_accepted"}}, {"metadata": {"background_pending": True}},
])
async def test_review_requires_current_turn_write_and_successful_work(options):
    rail, ctx = await _turn(**options)
    await rail.after_model_call(ctx)
    ctx.agent._llm.invoke.assert_not_awaited()
    ctx.agent.ability_manager.execute.assert_not_awaited()


@pytest.mark.parametrize("response", [
    None, AssistantMessage(content=" "), create_tool_call_response("read", "{}"),
    AssistantMessage(content="Partial text", finish_reason="length"),
])
async def test_incomplete_response_or_retry_skips_review(response):
    rail, ctx = await _turn()
    ctx.inputs.response = response
    if response is None:
        ctx.exception = TimeoutError()
    await rail.after_model_call(ctx)
    ctx.agent._llm.invoke.assert_not_awaited()


@pytest.mark.parametrize("extra,attribution", [
    ({"_finalizing_max_iterations": True}, {}), ({}, {"team_id": "team"}), ({}, {"depth": 1}),
])
async def test_no_review_in_forced_summary_team_or_subagent(extra, attribution):
    rail, ctx = await _turn()
    ctx.extra.update(extra)
    ctx.context_usage_attribution.update(attribution)
    await rail.after_model_call(ctx)
    ctx.agent._llm.invoke.assert_not_awaited()


async def test_review_leaves_loop_controls_intact():
    rail, ctx = await _turn()
    ctx.request_model_continue()
    await rail.after_model_call(ctx)
    assert ctx.consume_model_continue_request()
    await rail.before_steering_drain(ctx)
    await rail.after_model_call(ctx)
    ctx.agent._llm.invoke.assert_not_awaited()


async def test_hidden_tool_or_old_receipt_with_reused_call_id_is_ineligible():
    rail, ctx = await _turn()
    tools = ctx.inputs.tools
    ctx.inputs.tools = []
    await rail.after_model_call(ctx)
    ctx.inputs.tools = tools
    ctx.inputs.messages[0].content = "Old receipt with a reused call ID"
    await rail.after_model_call(ctx)
    ctx.agent._llm.invoke.assert_not_awaited()


@pytest.mark.parametrize("snapshot", [
    {"revision": "external", "todos": [_OLD, _NEW]},
    {"revision": "current", "todos": [_OLD, {**_NEW, "status": "completed"}]},
    {"revision": "current", "todos": []},
])
async def test_no_review_for_replaced_or_finished_list(snapshot):
    rail, ctx = await _turn()
    rail.tools[0].load_snapshot.return_value = snapshot
    await rail.after_model_call(ctx)
    ctx.agent._llm.invoke.assert_not_awaited()


async def test_conflict_invalidates_previous_write():
    rail, ctx = await _turn()
    response = ctx.inputs
    ctx.inputs = ToolCallInputs(tool_name="todo_write", tool_result={"conflict": True, "revision": "current"})
    await rail.after_tool_call(ctx)
    ctx.inputs = response
    await rail.after_model_call(ctx)
    ctx.agent._llm.invoke.assert_not_awaited()


@pytest.mark.parametrize("language,phrase", [("cn", "全部完成"), ("en", "every listed task is complete")])
async def test_isolated_review_prompt_uses_agent_language(language, phrase):
    rail, ctx = await _turn()
    rail.system_prompt_builder = SimpleNamespace(language=language)
    await rail.after_model_call(ctx)
    prompt = ctx.agent._llm.invoke.await_args.args[0][0].content
    assert phrase in prompt
    assert "true" in prompt and "false" in prompt


@pytest.mark.parametrize("reply", [
    AssistantMessage(content="false"),
    AssistantMessage(content="true", finish_reason="length"),
    AssistantMessage(content="True"),
    AssistantMessage(content='"true"'),
    AssistantMessage(content="1"),
    AssistantMessage(content="true, all done"),
    AssistantMessage(content="```json\ntrue\n```"),
    AssistantMessage(content='{"id":"2","status":"pending"}'),
    AssistantMessage(content='[{"id":"new","status":"completed"}]'),
    create_tool_call_response("todo_write", "{}"),
    TimeoutError(),
])
async def test_rejected_review_does_not_retry_or_replace_answer(reply):
    rail, ctx = await _turn()
    ctx.agent._llm.invoke.side_effect = [reply]
    await rail.after_model_call(ctx)
    await rail.after_model_call(ctx)
    ctx.agent._llm.invoke.assert_awaited_once()
    ctx.agent.ability_manager.execute.assert_not_awaited()
    assert ctx.inputs.response.content == "Created report."


async def test_steering_during_review_prevents_write():
    rail, ctx = await _turn()
    ctx.bind_steering_queue(asyncio.Queue())

    async def review(*args, **kwargs):
        ctx.push_steering("Stop")
        return AssistantMessage(content="true")

    ctx.agent._llm.invoke.side_effect = review
    await rail.after_model_call(ctx)
    ctx.agent.ability_manager.execute.assert_not_awaited()
    assert ctx.drain_steering() == ["Stop"]


async def test_review_cancellation_propagates():
    rail, ctx = await _turn()
    ctx.agent._llm.invoke.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await rail.after_model_call(ctx)
    ctx.agent.ability_manager.execute.assert_not_awaited()
