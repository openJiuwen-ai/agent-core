# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""The browser rail and synchronous dispatch must agree on one wall-clock deadline."""

import asyncio
from types import SimpleNamespace

import pytest

from openjiuwen.core.foundation.tool import ToolCard
from openjiuwen.core.session import with_session
from openjiuwen.core.session.agent import Session
from openjiuwen.core.single_agent import AgentCard
from openjiuwen.core.single_agent.ability_manager import AbilityManager
from openjiuwen.harness.schema.config import DeepAgentConfig
from openjiuwen.harness.tools.browser_move.playwright_runtime import runtime
from openjiuwen.harness.tools.subagent import task_tool


def _dispatcher(**settings):
    agent = SimpleNamespace(deep_config=DeepAgentConfig(subagent_timeouts={"browser_agent": settings}))
    return task_tool.create_task_tool(parent_agent=agent, available_agents="browser_agent")[0]


@pytest.mark.parametrize(("task", "settings", "expected"), [
    ("Read the weather", {}, 300),
    ("Read the title", {"simple_task_timeout_s": None}, 300),
    ("Compare prices", {}, 600),
    ("Open the homepage", {"simple_task_timeout_s": 900}, 900),
    ("Reserve a room", {"complex_task_timeout_s": 1800}, 1800),
    ("排序两个结果", {"complex_task_timeout_s": 1500, "task_timeout_s": 80}, 80),
])
def test_dispatch_and_direct_runtime_agree(monkeypatch, task, settings, expected):
    monkeypatch.delenv(task_tool.SUBAGENT_TASK_TIMEOUT_ENV, raising=False)
    tool = _dispatcher(**settings)
    session = Session(session_id="query")
    query = tool._prepare_browser_query(session, "query", task, "")
    assert query.record["budget_s"] == expected
    assert query.record["deadline_at"] == query.record["started_at"] + expected
    manager = AbilityManager()
    inputs = {"subagent_type": "browser_agent", "task_description": task}
    assert manager.get_tool_call_timeout(tool, inputs) == expected + 5
    assert manager.get_tool_call_timeout(tool, {"subagent_type": "cua_agent"}) == 720
    assert manager.get_tool_call_timeout(tool, {"subagent_type": "code_agent"}) == 720

    state = runtime.BrowserRuntimeRail._build_phase_state(task)
    ctx = SimpleNamespace(agent=tool.parent_agent, inputs=None, extra={})
    remaining = runtime.BrowserRuntimeRail._bind_shared_task_deadline(ctx, session, state)
    assert state["deadline_budget_s"] == expected
    assert expected - 1 < remaining <= expected


def test_focused_resume_preserves_original_budget_and_charges_gap(monkeypatch):
    now = 1000.0
    clock = SimpleNamespace(time=lambda: now, monotonic=lambda: now)
    monkeypatch.setattr(task_tool, "time", clock)
    monkeypatch.setattr(runtime, "time", clock)
    monkeypatch.delenv(task_tool.SUBAGENT_TASK_TIMEOUT_ENV, raising=False)
    tool = _dispatcher(simple_task_timeout_s=60, complex_task_timeout_s=1200)
    session = Session(session_id="query")
    first = tool._prepare_browser_query(session, "query", "Compare two products", "")
    first.record["sub_session_id"] = "child"
    tool._save_browser_result(session, first, {"status": "partial", "retryable": True})
    deadline = first.record["deadline_at"]
    # Rebuilding the agent or shortening the follow-up description must not buy or lose task time.
    tool = _dispatcher(simple_task_timeout_s=30, complex_task_timeout_s=100)
    now += 245
    resume = {"subagent_type": "browser_agent", "task_description": "Read the title", "resume_task_id": "child"}

    @with_session()
    def dispatch_budget(session):
        return AbilityManager().get_tool_call_timeout(tool, resume)

    assert dispatch_budget(session) == 955 + 5
    second = tool._prepare_browser_query(session, "query", resume["task_description"], "child")
    assert second.record["deadline_at"] == deadline
    assert second.record["budget_s"] == 1200
    state = runtime.BrowserRuntimeRail._build_phase_state("Read the title")
    ctx = SimpleNamespace(agent=tool.parent_agent, inputs=None, extra={"run_context": tool._browser_run_context(second)})
    assert runtime.BrowserRuntimeRail._bind_shared_task_deadline(ctx, session, state) == 955
    assert state["deadline_at"] == deadline
    now = deadline + 1
    expired = tool._prepare_browser_query(session, "query", "Read the title", "child")
    assert expired.early_output.data["resume_denial_reason"] == "task_deadline_exhausted"


def test_shorter_parent_deadline_wins_for_both_layers():
    tool = _dispatcher(complex_task_timeout_s=1800)
    session = Session(session_id="outer")
    deadline = task_tool.time.time() + 40
    session.update_state({task_tool.EXECUTION_DEADLINE_STATE_KEY: deadline})
    query = tool._prepare_browser_query(session, "outer", "Compare prices", "")
    query.record["sub_session_id"] = "child"
    state = runtime.BrowserRuntimeRail._build_phase_state("Compare prices")
    ctx = SimpleNamespace(agent=tool.parent_agent, inputs=None, extra={"run_context": tool._browser_run_context(query)})
    remaining = runtime.BrowserRuntimeRail._bind_shared_task_deadline(ctx, session, state)
    assert state["deadline_at"] == query.record["deadline_at"] == deadline
    assert 0 < remaining <= 40


@pytest.mark.asyncio
@pytest.mark.parametrize(("card_limit", "work"), [(None, 1800), (120, 115)])
async def test_dispatch_deadline_reaches_child_and_actual_asyncio_timer(monkeypatch, card_limit, work):
    tool = _dispatcher(complex_task_timeout_s=1800)
    if card_limit is not None:
        tool.card.call_timeout = card_limit
    monkeypatch.delenv(task_tool.SUBAGENT_TASK_TIMEOUT_ENV, raising=False)
    session = Session(session_id="long-query")
    budgets = []
    actual_timeout = asyncio.timeout

    def record_timeout(delay):
        if delay is not None:
            budgets.append(delay)
        return actual_timeout(delay)

    async def answer(inputs):
        context = inputs["run"]["context"]["extra"]
        assert context["browser_query_budget_s"] == work
        return {"output": "done", "authoritative_browser_result": {"status": "completed", "retryable": False}}

    browser = SimpleNamespace(card=AgentCard(name="browser_agent"), invoke=answer)
    tool.parent_agent.create_subagent = lambda *_args, **_kwargs: browser
    monkeypatch.setattr(asyncio, "timeout", record_timeout)
    result = await tool.invoke({"subagent_type": "browser_agent", "task_description": "Compare prices"}, session=session)
    assert result.data["browser_result"]["status"] == "completed"
    assert budgets and all(work - 10 < delay <= work for delay in budgets)


def test_explicit_tool_or_environment_ceiling_is_preserved(monkeypatch):
    tool = _dispatcher(complex_task_timeout_s=1800)
    session = Session(session_id="legacy-config")
    monkeypatch.setenv(task_tool.SUBAGENT_TASK_TIMEOUT_ENV, "900")
    assert tool._prepare_browser_query(session, "legacy-config", "Compare prices", "").record["budget_s"] == 895
    tool.parent_agent.deep_config.tool_call_timeouts.tools["task_tool"] = 800
    assert tool._prepare_browser_query(session, "legacy-config", "Compare prices", "").record["budget_s"] == 795


@pytest.mark.parametrize(("source", "cap", "work", "transport"), [
    ("card", 120, 115, 120),
    ("card", 720, 715, 720),
    ("card", 0.1, 0.05, 0.1),
    ("card", 2400, 1800, 1805),
    ("policy", 120, 115, 120),
    ("policy", 720, 715, 720),
])
def test_explicit_card_or_registered_policy_bounds_dispatch_and_child(monkeypatch, source, cap, work, transport):
    monkeypatch.delenv(task_tool.SUBAGENT_TASK_TIMEOUT_ENV, raising=False)
    tool = _dispatcher(complex_task_timeout_s=1800, task_timeout_s=2000)
    manager = AbilityManager()
    tool.parent_agent.ability_manager = manager
    if source == "card":
        tool.card.call_timeout = cap
    else:
        manager.set_tool_call_timeouts({"tools": {"task_tool": cap}})
    manager.add(tool.card)
    inputs = {"subagent_type": "browser_agent", "task_description": "Compare prices"}
    assert manager.get_tool_call_timeout(tool, inputs) == transport
    session = Session(session_id="capped-query")
    query = tool._prepare_browser_query(session, "capped-query", inputs["task_description"], "")
    assert query.record["budget_s"] == work
    assert query.record["deadline_at"] == query.record["started_at"] + work


def test_generic_fallback_survives_card_round_trip_without_capping_browser(monkeypatch):
    monkeypatch.delenv(task_tool.SUBAGENT_TASK_TIMEOUT_ENV, raising=False)
    tool = _dispatcher(complex_task_timeout_s=1800)
    restored = ToolCard.model_validate(tool.card.model_dump())
    tool = task_tool.TaskTool(restored, tool.parent_agent)
    manager = AbilityManager()
    assert manager.get_tool_call_timeout(tool, {"subagent_type": "code_agent"}) == 720
    inputs = {"subagent_type": "browser_agent", "task_description": "Compare"}
    assert manager.get_tool_call_timeout(tool, inputs) == 1805
    assert tool.get_call_timeout(inputs, default_timeout=120) == 120


def test_explicit_null_card_keeps_cleanup_inside_framework_hard_limit(monkeypatch):
    from openjiuwen.core.single_agent import ability_manager

    monkeypatch.delenv(task_tool.SUBAGENT_TASK_TIMEOUT_ENV, raising=False)
    monkeypatch.setattr(ability_manager, "MAX_TOOL_CALL_TIMEOUT_HARD_LIMIT", 1000)
    tool = _dispatcher(complex_task_timeout_s=1800)
    tool.card.call_timeout = None
    inputs = {"subagent_type": "browser_agent", "task_description": "Compare prices"}
    assert AbilityManager().get_tool_call_timeout(tool, inputs) == 1000
    query = tool._prepare_browser_query(Session(session_id="hard-cap"), "hard-cap", inputs["task_description"], "")
    assert query.record["budget_s"] == 995


def test_smaller_card_limit_tightens_focused_resume_without_restarting_clock(monkeypatch):
    monkeypatch.delenv(task_tool.SUBAGENT_TASK_TIMEOUT_ENV, raising=False)
    now = 1000.0
    monkeypatch.setattr(task_tool, "time", SimpleNamespace(time=lambda: now))
    tool = _dispatcher(complex_task_timeout_s=1800)
    session = Session(session_id="resume-cap")
    first = tool._prepare_browser_query(session, "resume-cap", "Compare products", "")
    first.record["sub_session_id"] = "child"
    tool._save_browser_result(session, first, {"status": "partial", "retryable": True})
    now += 300
    tool.card.call_timeout = 120
    resume = tool._prepare_browser_query(session, "resume-cap", "Read the title", "child")
    assert resume.record["started_at"] == 1000
    assert resume.record["budget_s"] == 1800
    assert resume.record["deadline_at"] == now + 115
