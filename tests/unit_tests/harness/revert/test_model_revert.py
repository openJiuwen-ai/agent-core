# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""The model reads the revert list and asks for a revert; a person confirms or declines (V-07, V-08)."""
from __future__ import annotations

import json

import pytest

from openjiuwen.core.foundation.tool import Tool, ToolCard, ToolExposure
from openjiuwen.harness.revert.models import ActionKind, LaterChange, PlannedOperation, RevertAction, RevertPlan
from openjiuwen.harness.revert.reasons import NO_SIDE_EFFECT
from openjiuwen.harness.revert.tool import LIST_TOOL, REVERT_TOOL, render_plan
from tests.unit_tests.fixtures.deep_agent_interrupts import APPROVE, by_call_id, pending, run, scripted, tool_results_seen
from tests.unit_tests.fixtures.mock_llm import create_tool_call_response
from tests.unit_tests.harness.revert.support import agent, bash, manager, model, ops, runner  # noqa: F401

GEN = "printf report > report.md && printf B > a.csv"


def _revert_call(op_ids, call_id="u1", reason="that was wrong"):
    return create_tool_call_response("revert_operations", json.dumps({"op_ids": op_ids, "reason": reason}),
                                     tool_call_id=call_id)


def _workspace(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.csv").write_text("A")
    return ws


@pytest.mark.asyncio
async def test_the_model_reads_the_revert_list(tmp_path, runner):
    ws = _workspace(tmp_path)
    um = manager(tmp_path)
    llm = model(bash(GEN, "c1"), create_tool_call_response("list_revertible_operations", "{}", tool_call_id="l1"))
    with scripted(llm):
        await run(agent(ws, um), "make it", "s1")
    [(_, content)] = [r for r in tool_results_seen(llm, -1) if r[0] == "l1"]
    assert "#1 bash" in str(content) and "revertible" in str(content)
    assert await ops(um) and all(view.tool_name == "bash" for view in (await ops(um)).values()), \
        "listing is not an operation"


@pytest.mark.asyncio
async def test_a_model_revert_runs_only_after_the_person_approves(tmp_path, runner):
    ws = _workspace(tmp_path)
    um = manager(tmp_path)
    ag = agent(ws, um)
    llm = model(bash(GEN, "c1"), _revert_call([1]))
    with scripted(llm):
        paused = await run(ag, "make it", "s1")
        [(call_id, request)] = pending(paused)
        assert call_id == "u1" and (ws / "report.md").exists(), "nothing ran before the person answered"
        assert "#1 bash" in request.message and request.metadata["revert_plan"]["selected"] == [1]
        assert [o["value"] for o in request.ui_options] == ["allow_once", "reject"], \
            "a host offers no way to remember the answer: every model revert is asked"
        await run(ag, by_call_id("u1", APPROVE), "s1")

    assert not (ws / "report.md").exists() and (ws / "a.csv").read_text() == "A"
    [(_, content)] = [r for r in tool_results_seen(llm, -1) if r[0] == "u1"]
    assert "[撤销]" in str(content) or "[Revert]" in str(content), "the model gets the result as the tool result"
    revert_view = next(v for v in (await ops(um)).values() if v.revert_of == [1])
    assert revert_view.initiator.value == "model"


@pytest.mark.asyncio
async def test_a_model_revert_the_person_declines_changes_nothing(tmp_path, runner):
    ws = _workspace(tmp_path)
    um = manager(tmp_path)
    ag = agent(ws, um)
    llm = model(bash(GEN, "c1"), _revert_call([1]))
    with scripted(llm):
        await run(ag, "make it", "s1")
        await run(ag, by_call_id("u1", {"approved": False, "feedback": "keep it"}), "s1")

    assert (ws / "report.md").exists() and (ws / "a.csv").read_text() == "B"
    [(_, content)] = [r for r in tool_results_seen(llm, -1) if r[0] == "u1"]
    assert "declined" in str(content) and "keep it" in str(content)
    assert [v.op_id for v in (await ops(um)).values()] == [1], "no revert operation was recorded"


@pytest.mark.asyncio
async def test_a_model_revert_of_an_unknown_number_is_refused_without_asking(tmp_path, runner):
    ws = _workspace(tmp_path)
    um = manager(tmp_path)
    llm = model(bash(GEN, "c1"), _revert_call([42]))
    with scripted(llm):
        result = await run(agent(ws, um), "make it", "s1")
    assert pending(result) == []
    [(_, content)] = [r for r in tool_results_seen(llm, -1) if r[0] == "u1"]
    assert "not planned" in str(content) and "#42" in str(content)


class _OtherTool(Tool):
    def __init__(self, name="other_tool"):
        super().__init__(ToolCard(id=f"{name}_probe", name=name, description=f"Another tool: {name}.",
                                  input_params={"type": "object", "properties": {}}))

    async def invoke(self, inputs, **kwargs):
        return {"success": True}

    async def stream(self, inputs, **kwargs):
        yield await self.invoke(inputs, **kwargs)


@pytest.mark.asyncio
async def test_the_revert_tools_stay_visible_when_tools_load_progressively(tmp_path, runner):
    ws = _workspace(tmp_path)
    um = manager(tmp_path)
    deep = agent(ws, um, tools=[_OtherTool()], progressive_tool_enabled=True)
    with scripted(model()):
        await run(deep, "hello", "s1")
    exposure = {name: deep.ability_manager.get(name).exposure for name in ("other_tool", LIST_TOOL, REVERT_TOOL)}
    assert exposure == {"other_tool": ToolExposure.DEFERRED, LIST_TOOL: ToolExposure.DIRECT,
                        REVERT_TOOL: ToolExposure.DIRECT}, "the model can ask for a revert without tool_search"
    assert deep.ability_manager.get(REVERT_TOOL).parallel_safe is False, \
        "a revert scans like a call: another call of the same step must not run meanwhile"


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "args", "recorded"), [
    ("other_tool", {}, ["other_tool"]),
    ("cron", {"action": "list"}, []),  # A read through the dispatcher: neither layer is listed.
])
async def test_only_the_dispatched_tool_is_recorded(tmp_path, runner, name, args, recorded):
    um = manager(tmp_path)
    deep = agent(_workspace(tmp_path), um, tools=[_OtherTool(name)], progressive_tool_enabled=True)
    lookup = create_tool_call_response("tool_search", json.dumps({"query": name}), tool_call_id="lookup")
    call = create_tool_call_response("tool_call", json.dumps({"name": name, "args": args}), tool_call_id="dispatch")
    with scripted(model(lookup, call)):
        await run(deep, "use the deferred tool", "s1")
    assert [op.tool_name for op in (await ops(um)).values()] == recorded
    assert deep.ability_manager.get("tool_call").parallel_safe is False, \
        "dispatched calls run one at a time, so the scans around each see only its changes"


@pytest.mark.asyncio
@pytest.mark.parametrize(("shown", "title", "approve"), [
    ("en", "Revert requested by the model: that was wrong", "Revert"),
    ("cn", "模型申请撤销：that was wrong", "同意撤销"),
    (None, None, None),  # No host language: the agent's.
])
async def test_the_confirmation_reads_in_the_language_of_the_person_who_answers(
        tmp_path, runner, shown, title, approve):
    ws = _workspace(tmp_path)
    um = manager(tmp_path, display_language=(lambda: shown) if shown else None)
    llm = model(bash(GEN, "c1"), _revert_call([1]))
    with scripted(llm):
        [(_, request)] = pending(await run(agent(ws, um), "make it", "s1"))
    cn = (shown or um.language) == "cn"
    assert request.message.splitlines()[0] == (title or ("模型申请撤销：that was wrong" if cn
                                                         else "Revert requested by the model: that was wrong"))
    assert request.ui_options[0]["label"] == (approve or ("同意撤销" if cn else "Revert"))
    assert "#1 bash" in request.message and "report.md" in request.message, "paths stay as they are"


@pytest.mark.parametrize(("tool_name", "arguments"), [
    ("cron_delete_job", {"job_id": "inventory-control"}),
    ("cron", {"action": "remove", "jobId": "inventory-control"}),
])
def test_model_confirmation_names_the_job_and_uses_the_selected_language(tool_name, arguments):
    action = RevertAction(action_id="2:1", op_id=2, kind=ActionKind.COMMAND, target=tool_name,
                          detail=json.dumps(arguments))
    write = RevertAction(action_id="2:2", op_id=2, kind=ActionKind.WRITE, target="库存.csv",
                         overwrites={"库存.csv": LaterChange.CHANGED})
    operation = PlannedOperation(op_id=2, round=1, tool_name="cron", args_summary="inventory",
                                 actions=[action, write], blockers=[NO_SIDE_EFFECT])
    plan = RevertPlan(plan_id="p", session_id="s", selected=[2], operations=[operation],
                      reason="盘点", changed_after=["库存.csv"])
    cn = render_plan(plan, "cn")
    en = render_plan(plan, "en")
    assert "模型申请撤销：盘点" in cn and "删除定时任务 inventory-control" in cn
    assert "无法撤销：调用未声明工作区外的效果（side_effect）" in cn and "撤销会覆盖或删除之后的人为改动：库存.csv（改过）" in cn
    assert "Revert requested by the model: 盘点" in en and "Delete scheduled job inventory-control" in en
    assert f"cannot revert: {NO_SIDE_EFFECT}" in en and "库存.csv (changed)" in en
