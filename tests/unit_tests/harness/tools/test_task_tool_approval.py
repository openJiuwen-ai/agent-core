# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Test host confirmation for a synchronous TaskTool delegation."""

import json
import uuid

import pytest
import pytest_asyncio

from openjiuwen.core.common.constants.constant import INTERACTION
from openjiuwen.core.runner import Runner
from openjiuwen.core.session import InteractiveInput
from openjiuwen.core.single_agent.interrupt import InterruptKind
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.harness import create_deep_agent
from openjiuwen.harness.rails.interrupt.confirm_rail import ConfirmInterruptRail
from openjiuwen.harness.schema.config import SubAgentConfig
from openjiuwen.harness_protocol import (
    HarnessContext,
    HarnessInput,
    HostCapability,
    ToolApprovalDecision,
    ToolApprovalResponse,
)
from openjiuwen.harness_providers.native import DeepAgentHarness
from tests.unit_tests.fixtures.deep_agent_interrupts import CountingTool, fake_model, scripted, tool_results_seen
from tests.unit_tests.fixtures.mock_llm import MockLLMModel, create_text_response, create_tool_call_response


@pytest_asyncio.fixture
async def runner():
    await Runner.start()
    try:
        yield
    finally:
        await Runner.stop()


def echo_worker(name, echo, rail_type=ConfirmInterruptRail):
    return SubAgentConfig(
        agent_card=AgentCard(name=name),
        system_prompt="Echo a message only after approval.",
        tools=[echo],
        rails=[rail_type(tool_names=[echo.card.name])],
        enable_task_loop=False,
    )


def delegation(name, call_id):
    parameters = json.dumps({"subagent_type": name, "task_description": "Echo hello"})
    return create_tool_call_response("task_tool", parameters, tool_call_id=call_id)


@pytest.mark.level0
@pytest.mark.asyncio
@pytest.mark.parametrize("approved", [True, False])
@pytest.mark.parametrize("address", ["interrupt_id", "call_id", "keyed_dict", "raw_dict", "text"])
async def test_task_tool_returns_the_host_decision_to_the_paused_child(tmp_path, runner, approved, address):
    class TextConfirmationRail(ConfirmInterruptRail):
        async def resolve_interrupt(self, ctx, tool_call, user_input, auto_confirm_config=None):
            if isinstance(user_input, str):
                answer = self.find_own_answer(ctx.extra, tool_call.id)
                assert answer.unaddressed
                user_input = {"approved": user_input == "Approve the echo."}
            return await super().resolve_interrupt(ctx, tool_call, user_input, auto_confirm_config)

    echo = CountingTool("echo_message")
    agent = create_deep_agent(
        fake_model(),
        card=AgentCard(name="parent"),
        workspace=str(tmp_path),
        subagents=[echo_worker("echo_worker", echo, TextConfirmationRail)],
        enable_task_loop=False,
    )
    llm = MockLLMModel()
    llm.set_responses([
        delegation("echo_worker", "outer"),
        create_tool_call_response("echo_message", '{"x":"hello"}', tool_call_id="inner"),
        create_text_response("worker finished"),
        create_text_response("parent finished"),
    ])

    async def stream(query):
        inputs = {"query": query, "conversation_id": "test_task_tool_approval"}
        return [chunk async for chunk in agent.stream(inputs)]

    with scripted(llm):
        first = await stream("Delegate the echo.")
        [pause] = [chunk.payload.value for chunk in first if chunk.type == INTERACTION]
        assert pause.interrupt_kind == InterruptKind.CONFIRM
        assert pause.tool_call_id == "inner"
        assert echo.invoke_count == 0
        assert not any(chunk.type == "answer" for chunk in first)

        unrelated_answer = InteractiveInput()
        unrelated_answer.answer("stale-interrupt", {"approved": True})
        untouched = await stream(unrelated_answer)
        [restored_pause] = [chunk.payload.value for chunk in untouched if chunk.type == INTERACTION]
        assert restored_pause == pause
        assert echo.invoke_count == 0
        assert llm.call_count == 2

        decision = {"approved": approved, "feedback": "Please skip the echo."}
        if address == "interrupt_id":
            answer = InteractiveInput()
            answer.answer(pause.interrupt_id, decision)
        elif address == "call_id":
            answer = InteractiveInput()
            answer.update(pause.tool_call_id, decision)
        elif address == "keyed_dict":
            answer = {pause.tool_call_id: decision}
        elif address == "text":
            answer = "Approve the echo." if approved else "Deny the echo."
        else:
            answer = decision
        final = await stream(answer)

    assert [chunk.payload["output"] for chunk in final if chunk.type == "answer"] == ["parent finished"]
    assert echo.invoke_count == int(approved)
    assert tool_results_seen(llm)[-1] == ("outer", "worker finished")


@pytest.mark.level1
@pytest.mark.asyncio
async def test_task_tool_distinguishes_children_with_the_same_inner_call_id(tmp_path, runner):
    echoes = [CountingTool("echo_first"), CountingTool("echo_second")]
    agent = create_deep_agent(
        fake_model(),
        card=AgentCard(name="parallel_parent"),
        workspace=str(tmp_path),
        subagents=[echo_worker(f"worker_{index}", echo) for index, echo in enumerate(echoes)],
        parallel_tool_calls=False,
        enable_task_loop=False,
    )
    parent_response = delegation("worker_0", "outer_first")
    parent_response.tool_calls += delegation("worker_1", "outer_second").tool_calls
    llm = MockLLMModel()
    llm.set_responses([
        parent_response,
        create_tool_call_response("echo_first", "{}", tool_call_id="same_inner_id"),
        create_tool_call_response("echo_second", "{}", tool_call_id="same_inner_id"),
        create_text_response("first worker finished"),
        create_text_response("second worker finished"),
        create_text_response("parent finished"),
    ])

    async def stream(query):
        inputs = {"query": query, "conversation_id": "test_task_tool_independent_approval"}
        return [chunk async for chunk in agent.stream(inputs)]

    with scripted(llm):
        first = await stream("Delegate both echo tasks.")
        requests = {chunk.payload.value.tool_name: chunk.payload.value for chunk in first if chunk.type == INTERACTION}
        first_request, second_request = requests["echo_first"], requests["echo_second"]
        assert first_request.interrupt_id != second_request.interrupt_id

        ambiguous = InteractiveInput()
        ambiguous.update("same_inner_id", {"approved": True})
        for reply in (ambiguous, {"same_inner_id": {"approved": True}}, {"approved": True}, "yes"):
            still_waiting = await stream(reply)
            assert [chunk.payload.value for chunk in still_waiting if chunk.type == INTERACTION] == [
                first_request, second_request,
            ]
            assert [echo.invoke_count for echo in echoes] == [0, 0]

        first_answer = InteractiveInput()
        first_answer.answer(first_request.interrupt_id, {"approved": True})
        remaining = await stream(first_answer)
        [pending] = [chunk.payload.value for chunk in remaining if chunk.type == INTERACTION]
        assert pending.interrupt_id == second_request.interrupt_id
        assert [echo.invoke_count for echo in echoes] == [1, 0]

        second_answer = InteractiveInput()
        second_answer.answer(second_request.interrupt_id, {"approved": True})
        final = await stream(second_answer)

    assert [chunk.payload["output"] for chunk in final if chunk.type == "answer"] == ["parent finished"]
    assert [echo.invoke_count for echo in echoes] == [1, 1]


@pytest.mark.level1
@pytest.mark.asyncio
@pytest.mark.parametrize("nested", [False, True], ids=["direct", "nested"])
async def test_native_host_receives_each_delegated_approval(tmp_path, runner, nested):
    echoes = [CountingTool("echo_first"), CountingTool("echo_second")]
    requests = []

    class Host:
        async def handle(self, request):
            requests.append(request)
            return ToolApprovalResponse(request_id=request.request_id, decision=ToolApprovalDecision.ALLOW)

    def make_parent(name, subagents):
        return create_deep_agent(
            fake_model(),
            card=AgentCard(name=name),
            workspace=str(tmp_path),
            subagents=subagents,
            parallel_tool_calls=False,
            enable_task_loop=False,
        )

    workers = [echo_worker(f"worker_{index}", echo) for index, echo in enumerate(echoes)]

    def factory(_context):
        children = [make_parent("coordinator", workers)] if nested else workers
        return make_parent("native_parent", children)

    first = delegation("worker_0", "outer_first")
    first.tool_calls += delegation("worker_1", "outer_second").tool_calls
    llm = MockLLMModel()
    llm.set_responses([
        *([delegation("coordinator", "root_delegation")] if nested else []),
        first,
        create_tool_call_response("echo_first", "{}", tool_call_id="shared_call_id"),
        create_tool_call_response("echo_second", "{}", tool_call_id="shared_call_id"),
        create_text_response("first worker finished"),
        create_text_response("second worker finished"),
        *([create_text_response("coordinator finished")] if nested else []),
        create_text_response("parent finished"),
    ])
    harness = DeepAgentHarness(factory)
    context = HarnessContext(
        agent_name="native", agent_id="native_agent", host_session_id=f"native-{uuid.uuid4().hex}",
        system_prompt="", host_capabilities=frozenset({HostCapability.TOOL_APPROVAL}), interactions=Host(),
    )
    with scripted(llm):
        await harness.start(context)
        try:
            receipt = await harness.send(HarnessInput(content="Delegate both echo tasks."))
            events = [event async for event in harness.turn_events(receipt.turn_id)]
        finally:
            await harness.stop()

    assert [request.call_id for request in requests] == ["shared_call_id", "shared_call_id"]
    assert len({request.request_id for request in requests}) == 2
    assert [echo.invoke_count for echo in echoes] == [1, 1]
    assert events[-1].event.result.final_output == "parent finished"
