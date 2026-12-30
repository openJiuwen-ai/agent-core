# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Todo completion through real DeepAgent rounds and tool dispatch."""
from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from openjiuwen.core.foundation.llm import Model, ModelClientConfig, ModelRequestConfig
from openjiuwen.core.foundation.llm.schema.message_chunk import AssistantMessageChunk
from openjiuwen.core.foundation.tool import Tool, tool
from openjiuwen.core.runner import Runner
from openjiuwen.core.session.agent import Session, create_agent_session
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, AgentRail
from openjiuwen.harness import create_deep_agent
from openjiuwen.harness.deep_agent import DeepAgent
from openjiuwen.harness.rails.task_planning_rail import TaskPlanningRail
from openjiuwen.harness.schema.interaction import SendInputRequest
from openjiuwen.harness.tools.todo import TodoWriteTool
from tests.unit_tests.fixtures.mock_llm import create_text_response, create_tool_call_response


class _ToolObserver(AgentRail):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[str] = []

    async def after_tool_call(self, ctx: AgentCallbackContext) -> None:
        self.calls.append(ctx.inputs.tool_name)


def _make_agent(tmp_path: Path, generate_report: Tool, observer: _ToolObserver, task_loop: bool) -> DeepAgent:
    model = Model(
        model_client_config=ModelClientConfig(
            client_provider="OpenAI", api_key="test-key", api_base="http://unused.invalid", verify_ssl=False,
        ),
        model_config=ModelRequestConfig(model="scripted-todo-model"),
    )
    return create_deep_agent(
        model=model,
        workspace=str(tmp_path),
        auto_create_workspace=False,
        enable_sys_operation=False,
        enable_security_rail=False,
        enable_model_anomaly_detection_rail=False,
        enable_tool_resilience_rail=False,
        enable_task_loop=task_loop,
        tools=[generate_report],
        rails=[TaskPlanningRail(inject_prompt=False), observer],
    )


async def _ask(agent: DeepAgent, entry: str, session_id: str, query: str, expected: str) -> None:
    inputs = {"query": query, "conversation_id": session_id}
    if entry == "invoke":
        result = await agent.invoke(inputs)
        assert result["output"] == expected
        return
    if entry == "stream":
        events = [event async for event in agent.stream(inputs)]
    else:
        events = await _send_input(agent, inputs)
    assert [event.payload["output"] for event in events if event.type == "answer"] == [expected]
    assert [
        event.payload["content"] for event in events
        if event.type == "llm_output" and event.payload.get("content")
    ] == [expected]


async def _send_input(agent: DeepAgent, inputs: dict) -> list:
    stream = await agent.attach_output()
    assert stream is not None
    await agent.send_input(SendInputRequest(request_id=uuid.uuid4().hex, inputs=inputs))
    return [event async for event in stream]


@pytest.mark.asyncio
@pytest.mark.parametrize("entry,complete,concurrent_edit", [
    ("invoke", True, False), ("stream", True, False), ("send_input", True, False),
    ("send_input", False, False), ("send_input", True, True),
])
async def test_review_preserves_the_full_list_without_replaying_work(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, entry: str, complete: bool, concurrent_edit: bool,
) -> None:
    todos = [
        {"id": "A", "content": "Generate report", "status": "in_progress"},
        {"id": "B", "content": "Archive report", "status": "pending"},
        {"id": "C", "content": "Notify team", "status": "cancelled"},
    ]
    query = "Generate and archive a report."
    description = "Include all transactions for December."
    initial = [{**todos[0], "description": description}, *todos[1:]]
    receipt = "Generated and archived R-8424.pdf" if complete else "Generated R-8424.pdf"
    answer = "Report generated and archived." if complete else "Report generated. Archiving still pending."
    call_id = "call-generate-report"
    answers = iter([
        create_tool_call_response("todo_write", json.dumps({"todos": initial})),
        create_tool_call_response("generate_report", "{}", tool_call_id=call_id),
        create_text_response(answer),
        create_text_response("Paris."),
    ])

    async def stream(*args: Any, **kwargs: Any) -> AsyncIterator[AssistantMessageChunk]:
        response = next(answers)
        yield AssistantMessageChunk(
            content=response.content,
            tool_calls=response.tool_calls,
            usage_metadata=response.usage_metadata,
            finish_reason="tool_calls" if response.tool_calls else "stop",
        )

    generate = AsyncMock(return_value=receipt)

    @tool(description="Generate the requested report.")
    async def generate_report() -> str:
        return await generate()

    review = AsyncMock(return_value=create_text_response("true" if complete else "false"))

    async def invoke(self, messages, **kwargs):
        if kwargs.get("tools") == []:
            if concurrent_edit:
                writer = TodoWriteTool(tmp_path / "todo")
                snapshot = await writer.load_snapshot(session_id)
                snapshot["todos"][0]["status"] = "cancelled"
                await writer.invoke(snapshot, session=session)
            return await review(messages, **kwargs)
        return next(answers)

    monkeypatch.setattr(Model, "stream", stream)
    monkeypatch.setattr(Model, "invoke", invoke)
    observer = _ToolObserver()
    agent = _make_agent(tmp_path, generate_report, observer, task_loop=entry == "send_input")
    session_id = f"todo-{uuid.uuid4().hex}"
    todo_file = tmp_path / "todo" / session_id / "todo.json"
    # Capture persisted state at emission, even if the consumer reads the answer later.
    at_answer = []
    write_stream = Session.write_stream

    async def record_answer(self, data):
        if getattr(data, "type", None) == "answer":
            at_answer.append(todo_file.read_text(encoding="utf-8"))
        return await write_stream(self, data)

    monkeypatch.setattr(Session, "write_stream", record_answer)
    await Runner.start()
    try:
        if entry == "send_input":
            session = create_agent_session(session_id=session_id, card=agent.card)
            await session.pre_run(inputs={})
            await agent.start(session=session)
        await asyncio.wait_for(_ask(agent, entry, session_id, query, answer), 10)

        review.assert_awaited_once()
        assert review.await_args.kwargs["tools"] == []
        messages = review.await_args.args[0]
        payload = json.loads(messages[-1].content)
        assert payload["todos"] == todos
        assert query in json.dumps(payload["history"])
        assert receipt in payload["evidence"][call_id]["result"]
        assert payload["answer"] == answer
        assert payload["review_ids"] == ["A", "B"]
        expected_calls = ["todo_write", "generate_report"]
        if complete:
            expected_calls.append("todo_write")
        assert observer.calls == expected_calls
        saved = todo_file.read_text(encoding="utf-8")
        if entry != "invoke":
            assert at_answer == [saved]
        rows = json.loads(saved)
        assert [row["id"] for row in rows] == ["A", "B", "C"]
        assert [row["content"] for row in rows] == [todo["content"] for todo in todos]
        assert rows[0]["description"] == description
        if concurrent_edit:
            assert [row["status"] for row in rows] == ["cancelled", "pending", "cancelled"]
        elif complete:
            assert [row["status"] for row in rows] == ["completed", "completed", "cancelled"]
        else:
            assert [row["status"] for row in rows] == ["in_progress", "pending", "cancelled"]

        await asyncio.wait_for(_ask(agent, entry, session_id, "What is the capital of France?", "Paris."), 10)
        review.assert_awaited_once()
        assert observer.calls == expected_calls
        generate.assert_awaited_once_with()
        assert todo_file.read_text(encoding="utf-8") == saved
    finally:
        if entry == "send_input":
            await agent.stop()
        agent.ability_manager.teardown_tools()
        await Runner.stop()
