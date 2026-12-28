# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Independent browser reads and targeted repairs within one parent invocation."""

from types import SimpleNamespace

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.tool import ToolCard
from openjiuwen.core.session import with_session
from openjiuwen.core.session.agent import Session
from openjiuwen.core.single_agent import AgentCard
from openjiuwen.core.single_agent.ability_manager import AbilityManager
from openjiuwen.harness.schema.config import DeepAgentConfig
from openjiuwen.harness.tools.subagent import task_tool


@pytest.fixture
def browser(monkeypatch):
    monkeypatch.setattr(task_tool, "current_usage_invocation_id", lambda: "turn-1")
    monkeypatch.delenv(task_tool.SUBAGENT_TASK_TIMEOUT_ENV, raising=False)
    calls = []

    async def invoke(inputs):
        calls.append(inputs)
        return {"output": "title", "authoritative_browser_result": {"status": "completed", "retryable": False}}

    parent = SimpleNamespace(
        create_subagent=lambda *args, **kwargs: SimpleNamespace(card=AgentCard(name="browser_agent"), invoke=invoke),
        deep_config=DeepAgentConfig(subagent_timeouts={"browser_agent": {
            "simple_task_timeout_s": 60, "complex_task_timeout_s": 180,
        }}),
    )
    tool = task_tool.TaskTool(ToolCard(name="task_tool"), parent)
    return tool, Session(session_id="parent"), calls


def _inputs(task, resume_id=""):
    inputs = {"subagent_type": "browser_agent", "task_description": task}
    if resume_id:
        inputs["resume_task_id"] = resume_id
    return inputs


@pytest.mark.asyncio
async def test_two_sites_then_repeated_calls_and_explicit_corrections(browser):
    tool, session, calls = browser
    a = "Read the tab title of https://example.com/"
    b = "Read the tab title of https://www.iana.org/"
    first = await tool.invoke(_inputs(a), session=session)
    second = await tool.invoke(_inputs(b), session=session)
    assert [call["query"] for call in calls] == [a, b]
    assert first.data["query_id"] != second.data["query_id"]
    assert first.data["resume_task_id"] != second.data["resume_task_id"]
    assert all(not call["run"]["context"]["extra"]["browser_resume"] for call in calls)

    for text, prior in ((a, first), (b, second)):
        duplicate = await tool.invoke(_inputs(f"  {text}  "), session=session)
        assert duplicate.data["code"] == "browser_query_resume_not_allowed"
        assert duplicate.data["query_id"] == prior.data["query_id"]
    assert len(calls) == 2

    for prior in (second, first):
        resume_id = prior.data["resume_task_id"]
        correction = _inputs("Check the title again", resume_id)
        resumed = await tool.invoke(correction, session=session)
        assert resumed.data["query_id"] == prior.data["query_id"]
        assert calls[-1]["conversation_id"] == resume_id
        assert calls[-1]["run"]["context"]["extra"]["browser_resume"]
        denied = await tool.invoke(correction, session=session)
        assert denied.data["resume_denial_reason"] == "resume_limit_exhausted"
    assert len(calls) == 4


def test_timeout_lookup_and_dispatch_agree_for_new_and_explicit_tasks(browser, monkeypatch):
    tool, session, _ = browser
    now = 1000.0
    monkeypatch.setattr(task_tool, "time", SimpleNamespace(time=lambda: now))

    @with_session()
    def timeout(session, inputs):
        return AbilityManager().get_tool_call_timeout(tool, inputs)

    first = tool._prepare_browser_query(session, "parent", "Read the title", "")
    first.record["sub_session_id"] = "child-a"
    tool._save_browser_result(session, first, {"status": "completed"})
    now += 55
    assert timeout(session, _inputs("Compare prices")) == 185
    second = tool._prepare_browser_query(session, "parent", "Compare prices", "")
    assert second.record["deadline_at"] == now + 180
    second.record["sub_session_id"] = "child-b"
    tool._save_browser_result(session, second, {"status": "completed"})
    assert timeout(session, _inputs("Correct B", "child-b")) == 185
    assert timeout(session, _inputs("Correct A", "child-a")) == 10
    now += 10
    expired = tool._prepare_browser_query(session, "parent", "Correct A", "child-a")
    assert expired.early_output.data["resume_denial_reason"] == "task_deadline_exhausted"
    session.update_state({task_tool.EXECUTION_DEADLINE_STATE_KEY: now + 20})
    assert timeout(session, _inputs("Third task")) == 25
    third = tool._prepare_browser_query(session, "parent", "Third task", "")
    assert third.record["deadline_at"] == now + 20


@pytest.mark.parametrize("execution", [
    {"business_effects": [{"executed": True}]},
    {"unresolved": ["write"]},
    {"recent": [{"impact": "unknown", "executed": True}]},
])
def test_changed_description_does_not_reopen_recorded_writes(browser, execution):
    tool, session, _ = browser
    first = tool._prepare_browser_query(session, "parent", "Add to cart", "")
    first.record["sub_session_id"] = "cart"
    tool._save_browser_result(session, first, {"status": "completed", "execution": execution})
    repeat = tool._prepare_browser_query(session, "parent", "Add item again", "")
    assert repeat.early_output.data["code"] == "browser_query_resume_not_allowed"
    assert repeat.record["query_id"] == first.record["query_id"]


@pytest.mark.asyncio
async def test_active_sibling_blocks_new_work_and_concurrent_repair(browser):
    tool, session, calls = browser
    first = await tool.invoke(_inputs("Read A"), session=session)
    create = tool.parent_agent.create_subagent
    overlaps = []

    async def check_during_b(inputs):
        tool.parent_agent.create_subagent = create
        for other in (_inputs("Read C"), _inputs("Correct A", first.data["resume_task_id"])):
            overlaps.append(await tool.invoke(other, session=session))
        return {"output": "title", "authoritative_browser_result": {"status": "completed", "retryable": False}}

    tool.parent_agent.create_subagent = lambda *a, **kw: SimpleNamespace(
        card=AgentCard(name="browser_agent"), invoke=check_during_b,
    )
    second = await tool.invoke(_inputs("Read B"), session=session)
    assert len(overlaps) == 2
    for overlap in overlaps:
        assert overlap.data["code"] == "browser_query_already_running"
        assert overlap.data["resume_task_id"] == second.data["resume_task_id"]
    assert not tool._active_browser_queries
    third = await tool.invoke(_inputs("Read C"), session=session)
    assert calls[-1]["query"] == "Read C"
    assert len({result.data["query_id"] for result in (first, second, third)}) == 3


@pytest.mark.parametrize("status", ["partial", "blocked"])
def test_partial_sibling_keeps_implicit_repair_and_deadline(browser, status):
    tool, session, _ = browser
    first = tool._prepare_browser_query(session, "parent", "Read A", "")
    first.record["sub_session_id"] = "child-a"
    tool._save_browser_result(session, first, {"status": "completed"})
    second = tool._prepare_browser_query(session, "parent", "Read B", "")
    second.record["sub_session_id"] = "child-b"
    tool._save_browser_result(session, second, {"status": status, "retryable": True})
    repair = tool._prepare_browser_query(session, "parent", "Find the missing title", "")
    assert repair.resume_task_id == "child-b"
    assert repair.record["deadline_at"] == second.record["deadline_at"]
    assert repair.record["resume_count"] == 1
    assert "Focused repair instruction" in repair.task_description


@pytest.mark.asyncio
async def test_resume_requires_a_known_child_in_this_parent_session(browser, monkeypatch):
    tool, session, calls = browser
    await tool.invoke(_inputs("Read A"), session=session)
    second = await tool.invoke(_inputs("Read B"), session=session)
    correction = _inputs("Check B", second.data["resume_task_id"])
    with pytest.raises(BaseError):
        await tool.invoke(correction, session=Session(session_id="different-parent"))
    with pytest.raises(BaseError):
        await tool.invoke(_inputs("Check B", "parent_sub_browser_agent_missing"), session=session)
    assert len(calls) == 2

    monkeypatch.setattr(task_tool, "current_usage_invocation_id", lambda: "turn-2")
    new_turn = await tool.invoke(_inputs("Read B"), session=session)
    assert new_turn.data["query_id"] == "turn-2"
    resumed = await tool.invoke(correction, session=session)
    assert resumed.data["query_id"] == second.data["query_id"]
    assert calls[-1]["conversation_id"] == second.data["resume_task_id"]
    assert calls[-1]["run"]["context"]["extra"]["browser_resume"]
