# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Independent browser reads and targeted repairs within one parent invocation."""

import asyncio
import json
import time
from copy import deepcopy
from types import SimpleNamespace

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.tool import ToolCard
from openjiuwen.core.session import with_session
from openjiuwen.core.session.agent import Session
from openjiuwen.core.single_agent import AgentCard
from openjiuwen.core.single_agent.ability_manager import AbilityManager
from openjiuwen.harness.rails.subagent import SubagentRail
from openjiuwen.harness.schema.config import DeepAgentConfig
from openjiuwen.harness.tools.browser_move.playwright_runtime import execution_journal as journal
from openjiuwen.harness.tools.browser_move.playwright_runtime.runtime import BrowserRuntimeRail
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
    fresh = await tool.invoke(_inputs("Read a third site"), session=session)
    assert len(calls) == 5
    assert fresh.data["query_id"] not in {first.data["query_id"], second.data["query_id"]}
    assert not calls[-1]["run"]["context"]["extra"]["browser_resume"]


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
    {"recent": [{"impact": "business", "executed": True}]},
    {"recent": [{"impact": "unknown", "requires_verification": True}]},
    {"recent": [{"impact": "unknown", "execution_state": "dispatched_unknown"}]},
])
def test_changed_description_does_not_reopen_recorded_writes(browser, execution):
    tool, session, _ = browser
    first = tool._prepare_browser_query(session, "parent", "Add to cart", "")
    first.record["sub_session_id"] = "cart"
    tool._save_browser_result(session, first, {"status": "completed", "execution": execution})
    repeat = tool._prepare_browser_query(session, "parent", "Add item again", "")
    assert repeat.early_output.data["code"] == "browser_query_resume_not_allowed"
    assert repeat.early_output.data["resume_denial_reason"] == "browser_write_requires_reconciliation"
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
    new_task = tool._prepare_browser_query(session, "parent", "Read C", "")
    assert not new_task.resume_task_id and new_task.early_output is None
    assert new_task.record["query_id"] not in (first.record["query_id"], second.record["query_id"])
    repair = tool._prepare_browser_query(session, "parent", "  Read B  ", "")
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


@pytest.mark.parametrize("operation", ["click", "tabs", "evaluate", "press_key", "batch_interact"])
def test_ordinary_unknown_impact_does_not_block_next_task(browser, operation):
    tool, session, _ = browser
    first = tool._prepare_browser_query(session, "parent", "Open the first site", "")
    first.record["sub_session_id"] = "child-a"
    execution = {
        "business_effects": [], "unresolved": [],
        "recent": [
            {"tool": f"browser_{operation}", "impact": "unknown", "execution_state": "acknowledged"},
            {"tool": "browser_click", "impact": "unknown", "execution_state": "rejected_before_dispatch"},
        ],
    }
    tool._save_browser_result(session, first, {"status": "completed", "execution": execution})
    second = tool._prepare_browser_query(session, "parent", "Open the second site", "")
    assert second.early_output is None and not second.resume_task_id
    assert first.record["query_id"] != second.record["query_id"]


@pytest.mark.parametrize("status", ["completed", "partial", "blocked", "failed"])
def test_exhausted_task_cannot_claim_a_new_description(browser, status):
    tool, session, _ = browser
    old = tool._prepare_browser_query(session, "parent", "Read A", "")
    old.record.update(sub_session_id="child-a", resume_count=1)
    tool._save_browser_result(session, old, {"status": status, "retryable": False})
    new = tool._prepare_browser_query(session, "parent", "Read B", "")
    assert new.early_output is None and new.resume_task_id == ""
    assert new.record["resume_count"] == 0 and new.record["query_id"] != old.record["query_id"]
    for description, resume_id in (("Read A", ""), ("Correct A", "child-a")):
        denied = tool._prepare_browser_query(session, "parent", description, resume_id)
        assert denied.early_output.data["resume_denial_reason"] == "resume_limit_exhausted"


@pytest.mark.parametrize("expired", [False, True])
def test_partial_without_recovery_keeps_its_own_timeout(browser, expired):
    tool, session, _ = browser
    old = tool._prepare_browser_query(session, "parent", "Read A", "")
    old.record["sub_session_id"] = "child-a"
    if expired:
        old.record["deadline_at"] = 1
    tool._save_browser_result(session, old, {"status": "partial", "retryable": expired})

    @with_session()
    def timeout(session):
        return AbilityManager().get_tool_call_timeout(tool, _inputs("Compare suppliers"))

    assert timeout(session) == 185
    new = tool._prepare_browser_query(session, "parent", "Compare suppliers", "")
    assert new.early_output is None and new.record["budget_s"] == 180
    known = tool._prepare_browser_query(session, "parent", "Read A", "")
    expected = "task_deadline_exhausted" if expired else "result_not_retryable"
    assert known.early_output.data["resume_denial_reason"] == expected


@pytest.mark.parametrize("action", ["new", "close"])
@pytest.mark.parametrize("receipt", ["dispatched", "dispatched_unknown"])
def test_interrupted_tab_keeps_dispatch_facts_without_locking_new_work(browser, action, receipt):
    tool, session, _ = browser
    child = Session(session_id="tabs")
    state = BrowserRuntimeRail._build_phase_state("Manage browser tabs")
    state["deadline_at"] = 1
    journal.save(child, state)
    args = {"action": action, "url": "https://example.com/"} if action == "new" else {"action": action, "index": 0}
    call = SimpleNamespace(tool_name="mcp_pw123_browser_tabs", tool_args=args, tool_call=SimpleNamespace(id="tab"))
    journal.prepare(child, call)
    with journal.execution_scope(child, call):
        journal.mark_dispatched()
    if receipt == "dispatched_unknown":
        journal.record_result(child, call, {"success": False}, {"error": "cancelled"})
    result = BrowserRuntimeRail.interrupted_task_result(child, "task_deadline_exhausted")["authoritative_browser_result"]
    entry = result["execution"]["recent"][0]
    assert entry["execution_state"] == receipt and entry.get("executed") is not True
    assert entry["impact"] == entry["steps"][0]["impact"] == "local_ui"
    assert not result["execution"]["unresolved"] and "unknown_browser_write" not in result["missing_fields"]

    old = tool._prepare_browser_query(session, "parent", "Manage browser tabs", "")
    old.record.update(sub_session_id="tabs", deadline_at=1)
    tool._save_browser_result(session, old, result)
    assert tool._prepare_browser_query(session, "parent", "Read another site", "").early_output is None
    timeout = tool._existing_browser_query_output(old.record, code="browser_query_deadline_expired")
    message = json.loads(tool.render_for_llm(timeout))["browser_orchestration"]
    assert message["browser_result"]["recommended_recovery"] == "report_retained_facts_without_retry"
    assert "task_deadline_exhausted" in message["reporting_guidance"]
    denied = tool._prepare_browser_query(session, "parent", "Retry tabs", "tabs")
    assert denied.early_output.data["resume_denial_reason"] == "task_deadline_exhausted"


def test_legacy_tab_receipt_has_no_write_risk_but_cannot_mask_a_write(browser):
    tool, session, _ = browser
    tab = {
        "tool": "mcp_pw123_browser_tabs", "impact": "unknown", "execution_state": "dispatched_unknown",
        "steps": [{"op": "tabs", "impact": "unknown", "execution_state": "dispatched_unknown"}],
    }
    old = tool._prepare_browser_query(session, "parent", "Manage tabs", "")
    old.record.update(sub_session_id="tabs", deadline_at=1)
    execution = {"recent": [tab], "unresolved": [tab], "business_effects": []}
    tool._save_browser_result(session, old, {"status": "partial", "execution": execution})
    assert tool._prepare_browser_query(session, "parent", "Read B", "").early_output is None
    assert tool._load_browser_query_records(session)["turn-1"]["browser_result"]["execution"] == execution
    for other in (
        {**tab, "tool": "browser_evaluate"},
        {**tab, "steps": [{"op": "click", "impact": "business"}]},
        {**tab, "requires_verification": True},
        {**tab, "impact": "business"},
    ):
        for key in ("recent", "unresolved", "business_effects"):
            mixed = {**execution, key: [tab, other]}
            assert tool._has_browser_write_risk({"browser_result": {"execution": mixed}})


@pytest.mark.parametrize("limit", [
    "task_deadline_exhausted", "task_deadline_insufficient_for_action", "parent_deadline",
    "resume_limit_exhausted", "result_not_retryable",
])
@pytest.mark.asyncio
async def test_uncertain_script_with_no_recovery_does_not_prompt_an_impossible_resume(browser, limit):
    tool, session, calls = browser
    old = tool._prepare_browser_query(session, "parent", "Check the page", "")
    child_id = "parent_sub_browser_agent_page"
    old.record.update(sub_session_id=child_id, resume_count=int(limit == "resume_limit_exhausted"))
    if limit == "task_deadline_exhausted":
        old.record["deadline_at"] = 1
    if limit == "task_deadline_insufficient_for_action":
        old.record["deadline_at"] = time.time() + 3
    if limit == "parent_deadline":
        session.update_state({task_tool.EXECUTION_DEADLINE_STATE_KEY: 1})
    child = Session(session_id=child_id)
    state = BrowserRuntimeRail._build_phase_state("Check the page")
    state.update(deadline_at=old.record["deadline_at"], resume_count=old.record["resume_count"])
    journal.save(child, state)
    call = SimpleNamespace(tool_name="browser_evaluate", tool_call=SimpleNamespace(id="js"),
                           tool_args={"function": "() => document.querySelector('button').click()", "read_only": True})
    journal.prepare(child, call)
    with journal.execution_scope(child, call):
        journal.mark_dispatched()
    journal.record_result(child, call, {"success": False}, {"error": "cancelled"})
    execution = journal.project(journal.task_state(child))
    assert execution["unresolved"][0]["steps"][0]["op"] == "evaluate"
    interrupted = BrowserRuntimeRail.interrupted_task_result(child, "worker_reported_incomplete")
    can_resume_child = limit in ("parent_deadline", "result_not_retryable")
    assert interrupted["authoritative_browser_result"]["retryable"] is can_resume_child
    assert ("read_and_reconcile_before_business_retry" in interrupted["output"]) is can_resume_child
    # Rebuild a historical result whose child did recommend a read, but whose
    # parent can no longer grant one.
    tool._save_browser_result(session, old, {
        "status": "partial", "retryable": limit != "result_not_retryable", "execution": execution,
        "recommended_recovery": execution["recovery"],
    })
    expected = "task_deadline_exhausted" if limit == "parent_deadline" else limit
    blocked = await tool.invoke(_inputs("Read B"), session=session)
    assert blocked.data["resume_denial_reason"] == "browser_write_requires_reconciliation"
    retry = await tool.invoke(_inputs("Check prior action", child_id), session=session)
    assert retry.data["resume_denial_reason"] == expected
    for output in (blocked, retry):
        message = json.loads(tool.render_for_llm(output))["browser_orchestration"]
        assert expected in message["reporting_guidance"] and "cannot resume" in message["reporting_guidance"]
        assert "read_and_reconcile_before_business_retry" not in tool.render_for_llm(output)
        assert message["browser_result"]["execution"]["unresolved"] == execution["unresolved"]
    assert not calls
    assert tool._load_browser_query_records(session)["turn-1"]["browser_result"]["execution"] == execution


@pytest.mark.asyncio
async def test_resumed_child_cannot_offer_another_check_after_parent_limit(browser):
    tool, session, _ = browser
    old = tool._prepare_browser_query(session, "parent", "Check page", "")
    child_id = "parent_sub_browser_agent_page"
    old.record["sub_session_id"] = child_id
    result = {
        "status": "partial", "retryable": True, "resume_count": 0,
        "execution": {"unresolved": [{"impact": "unknown"}], "recovery": "read_and_reconcile_before_business_retry"},
        "recommended_recovery": "read_and_reconcile_before_business_retry",
    }
    expected_unresolved = deepcopy(result["execution"]["unresolved"])
    tool._save_browser_result(session, old, deepcopy(result))

    async def invoke(inputs):
        return {"authoritative_browser_result": deepcopy(result), "result_type": "error"}

    tool.parent_agent.create_subagent = lambda *a, **kw: SimpleNamespace(
        card=AgentCard(name="browser_agent"), invoke=invoke,
    )
    resumed = await tool.invoke(_inputs("Inspect once", child_id), session=session)
    assert not resumed.data["retryable"] and not resumed.data["browser_result"]["retryable"]
    assert "read_and_reconcile_before_business_retry" not in tool.render_for_llm(resumed)
    assert resumed.data["browser_result"]["execution"]["unresolved"] == expected_unresolved
    saved = tool._load_browser_query_records(session)[old.record["query_id"]]
    assert saved["browser_result"]["execution"]["unresolved"] == expected_unresolved
    blocked = await tool.invoke(_inputs("Read B"), session=session)
    assert "resume_limit_exhausted" in blocked.data["reporting_guidance"]


def test_unresolved_write_does_not_silently_resume_on_new_work(browser):
    tool, session, _ = browser
    old = tool._prepare_browser_query(session, "parent", "Add to cart", "")
    old.record["sub_session_id"] = "cart"
    tool._save_browser_result(session, old, {
        "status": "partial", "retryable": True, "execution": {"unresolved": [{"impact": "unknown"}]},
    })
    blocked = tool._prepare_browser_query(session, "parent", "Start another task", "")
    assert blocked.early_output.data["resume_denial_reason"] == "browser_write_requires_reconciliation"
    message = json.loads(tool.render_for_llm(blocked.early_output))["browser_orchestration"]
    assert "resume_task_id" in message["reporting_guidance"]
    assert message["resume_task_id"] == "cart"
    assert blocked.record["resume_count"] == 0
    repair = tool._prepare_browser_query(session, "parent", "Check the cart", "cart")
    assert repair.early_output is None and repair.resume_task_id == "cart"


@pytest.mark.asyncio
@pytest.mark.parametrize("execution", [
    {"business_effects": [{"impact": "business", "executed": True}]},
    {"unresolved": [{"impact": "unknown", "tool": "browser_evaluate"}]},
    {"recent": [{"impact": "unknown", "execution_state": "dispatched_unknown"}]},
])
async def test_fallback_uses_one_write_boundary_across_descriptions(browser, monkeypatch, execution):
    tool, session, calls = browser
    monkeypatch.setattr(task_tool, "current_usage_invocation_id", lambda: None)
    old = tool._prepare_browser_query(session, "parent", "First", "")
    child = "parent_sub_browser_agent_first"
    old.record["sub_session_id"] = child
    tool._save_browser_result(session, old, {"status": "partial", "retryable": True, "execution": execution})

    rebuilt = task_tool.TaskTool(tool.card, tool.parent_agent)
    blocked = await rebuilt.invoke(_inputs("Second"), session=session)
    assert blocked.data["resume_denial_reason"] == "browser_write_requires_reconciliation"
    assert blocked.data["resume_task_id"] == child and not calls
    await rebuilt.invoke(_inputs("Verify the first action", child), session=session)
    assert len(calls) == 1 and calls[0]["conversation_id"] == child
    assert calls[0]["run"]["context"]["extra"]["browser_resume"] is True


@pytest.mark.asyncio
async def test_parent_turn_without_usage_id_does_not_inherit_previous_writes(browser, monkeypatch):
    tool, session, calls = browser
    monkeypatch.setattr(task_tool, "current_usage_invocation_id", lambda: None)
    rail = SubagentRail()
    ctx = SimpleNamespace(session=session, inputs=SimpleNamespace(query="Same user text"))
    await rail.before_invoke(ctx)
    first = tool._prepare_browser_query(session, "parent", "Read A", "")
    first.record["sub_session_id"] = "parent_sub_browser_agent_first"
    tool._save_browser_result(session, first, {
        "status": "partial", "retryable": False, "execution": {"unresolved": [{"impact": "unknown"}]},
    })
    blocked = await tool.invoke(_inputs("Read B"), session=session)
    assert blocked.data["resume_denial_reason"] == "browser_write_requires_reconciliation"
    await rail.before_invoke(ctx)
    again = await tool.invoke(_inputs("Read A"), session=session)
    assert again.data["query_id"] != first.record["query_id"] and len(calls) == 1


@pytest.mark.asyncio
async def test_restored_running_snapshot_does_not_own_browser_or_replay_interrupted_task(browser, monkeypatch):
    tool, session, calls = browser
    first = tool._prepare_browser_query(session, "parent", "Read A", "")
    child = "parent_sub_browser_agent_old"
    first.record["sub_session_id"] = child
    tool._save_browser_query_record(session, first.record)
    assert first.record["deadline_at"] > time.time()
    restored = Session(session_id="parent")
    restored.update_state(session.get_state())
    rebuilt = task_tool.TaskTool(tool.card, tool.parent_agent)
    monkeypatch.setattr(task_tool, "current_usage_invocation_id", lambda: "turn-2")
    fresh = await rebuilt.invoke(_inputs("Read B"), session=restored)
    assert fresh.data["query_id"] == "turn-2"
    assert fresh.data["browser_result"]["status"] == "completed"
    denied = await rebuilt.invoke(_inputs("Repeat A", child), session=restored)
    assert denied.data["code"] == "browser_query_resume_not_allowed"
    assert not denied.data["retryable"] and len(calls) == 1


@pytest.mark.asyncio
async def test_interrupted_resume_preserves_pending_effects_and_does_not_replay(browser):
    tool, session, calls = browser
    old = tool._prepare_browser_query(session, "parent", "Check cart", "")
    effects = [{"impact": "business", "execution_state": "dispatched_unknown"}]
    old.record.update(sub_session_id="parent_sub_browser_agent_cart", resume_count=1,
                      browser_result={"status": "partial", "retryable": True,
                                      "execution": {"unresolved": deepcopy(effects)}})
    tool._save_browser_query_record(session, old.record)
    denied = await tool.invoke(_inputs("Check cart"), session=session)
    assert denied.data["code"] == "browser_query_resume_not_allowed"
    assert denied.data["browser_result"]["execution"]["unresolved"] == effects
    blocked = await tool.invoke(_inputs("Another task"), session=session)
    assert blocked.data["resume_denial_reason"] == "browser_write_requires_reconciliation"
    assert not calls


@pytest.mark.asyncio
async def test_live_browser_blocks_rebuilt_tool_in_another_turn_until_cancelled(browser, monkeypatch):
    tool, session, calls = browser
    started = asyncio.Event()
    create = tool.parent_agent.create_subagent

    async def hold(inputs):
        started.set()
        await asyncio.Event().wait()

    tool.parent_agent.create_subagent = lambda *args, **kwargs: SimpleNamespace(
        card=AgentCard(name="browser_agent"), invoke=hold,
    )
    running = asyncio.create_task(tool.invoke(_inputs("Read A"), session=session))
    other = task_tool.TaskTool(tool.card, tool.parent_agent)
    same_id = Session(session_id="parent")
    try:
        await asyncio.wait_for(started.wait(), 3)
        tool.parent_agent.create_subagent = create
        monkeypatch.setattr(task_tool, "current_usage_invocation_id", lambda: "turn-2")
        busy = await other.invoke(_inputs("Read B"), session=same_id)
        assert busy.data.get("code") == "browser_query_already_running" and not calls
    finally:
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
    fresh = await other.invoke(_inputs("Read B"), session=same_id)
    assert fresh.data["query_id"] == "turn-2" and len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("rebuild", [False, True])
async def test_fallback_serializes_by_parent_and_releases_after_completion(browser, monkeypatch, rebuild):
    tool, session, _ = browser
    monkeypatch.setattr(task_tool, "current_usage_invocation_id", lambda: None)
    other = task_tool.TaskTool(ToolCard(name="task_tool"), tool.parent_agent) if rebuild else tool
    started, release = asyncio.Event(), asyncio.Event()
    create = tool.parent_agent.create_subagent

    async def hold_first(inputs):
        started.set()
        await release.wait()
        return {"output": "title", "authoritative_browser_result": {"status": "completed"}}

    tool.parent_agent.create_subagent = lambda *a, **kw: SimpleNamespace(
        card=AgentCard(name="browser_agent"), invoke=hold_first,
    )
    running = asyncio.create_task(tool.invoke(_inputs("Read A"), session=session))
    try:
        await asyncio.wait_for(started.wait(), 3)
        tool.parent_agent.create_subagent = create
        busy = await other.invoke(_inputs("Read B"), session=session)
        separate = await tool.invoke(_inputs("Read B"), session=Session(session_id="other"))
    finally:
        release.set()
        first = await running
    assert busy.data["code"] == "browser_query_already_running"
    assert separate.data["browser_result"]["status"] == "completed"
    second = await other.invoke(_inputs("Read B"), session=session)
    records = tool._load_browser_query_records(session)
    assert set(records) == {first.data["query_id"], second.data["query_id"]}
    assert all(record["status"] == "completed" for record in records.values())
    assert not tool._active_browser_queries


def test_late_result_cannot_restore_an_older_sibling_snapshot(browser, monkeypatch):
    tool, session, _ = browser
    one = tool._prepare_browser_query(session, "parent", "Read A", "")
    one.record["sub_session_id"] = "child-a"
    tool._save_browser_result(session, one, {"status": "partial", "retryable": True})
    monkeypatch.setattr(task_tool, "current_usage_invocation_id", lambda: "turn-2")
    two = tool._prepare_browser_query(session, "parent", "Read B", "")
    two.record["sub_session_id"] = "child-b"
    tool._save_browser_result(session, one, {"status": "completed"})
    tool._save_browser_result(session, two, {"status": "completed"})
    saved = tool._load_browser_query_records(session)
    assert set(saved) == {"turn-1", "turn-2"}
    assert all(item["status"] == "completed" for item in saved.values())
