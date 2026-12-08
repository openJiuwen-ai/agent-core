# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Planning and running a revert around rounds, retries, cancellation and the model's confirmation.

- A retry after a partial revert compares what is left with the call that still has to go back.
- A confirmed revert runs to its end and reports even when its caller is cancelled, twice.
- A revert that stopped half way, as when its process ended, is reported to the model once.
- A resumed round goes on with the round it paused; every round in progress counts as running.
- The model's confirmation reads its plan from the answered request and keeps an answer carried
  to a later resume; the model's tool runs only plans the model asked for in its own session.
"""
from __future__ import annotations

import asyncio
import json
import os
import random
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.session.interaction.interactive_input import InteractiveInput
from openjiuwen.core.single_agent.interrupt.state import RESUME_INTERRUPT_ANSWERS_KEY, InterruptAnswer
from openjiuwen.harness.rails.interrupt.confirm_rail import ConfirmInterruptRail
from openjiuwen.harness.rails.interrupt.interrupt_base import ApproveResult, InterruptResult, RejectResult
from openjiuwen.harness.revert import (
    EffectOutcome,
    LaterChange,
    RevertApproval,
    RevertConfirmPayload,
    RevertEventKind,
    RevertManager,
    RevertStatus,
)
from openjiuwen.harness.revert import manager as revert_manager_module
from openjiuwen.harness.revert import planning
from openjiuwen.harness.revert.dependencies import list_packages
from openjiuwen.harness.revert.models import ChangeKind, Initiator, OperationRecord, OpStatus, RevertPlan
from openjiuwen.harness.revert.reasons import STILL_RUNNING
from openjiuwen.harness.revert.tool import PLAN_ARG, REVERT_TOOL, RevertConfirmRail, RevertOperationsTool
from openjiuwen.harness.revert.workspace import WorkspaceSnapshot
from tests.unit_tests.fixtures.deep_agent_interrupts import APPROVE, by_call_id, pending, run, scripted
from tests.unit_tests.fixtures.mock_llm import MockLLMModel, create_tool_call_response
from tests.unit_tests.harness.revert.support import agent, bash, manager, model, rounds_of, runner  # noqa: F401
from tests.unit_tests.harness.revert.test_revert_effects import _venv

pytestmark = pytest.mark.skipif(os.name != "posix", reason="the shell commands and fakes are POSIX")


def _session(session_id: str = "s1"):
    return SimpleNamespace(get_session_id=lambda: session_id)


async def _command_op(um: RevertManager, session_id: str = "s1", status: OpStatus = OpStatus.SUCCEEDED) -> int:
    """An operation whose revert is one generated command."""
    store = um._revert_store()
    op_id = await store.next_op_id(session_id)
    await store.put_op(OperationRecord(session_id=session_id, workspace_key=um._workspace_key, op_id=op_id,
                                       round=1, tool_name="bash", status=status, generated_revert=["undo it"]))
    return op_id


def _revert_call(op_ids, call_id="u1"):
    return create_tool_call_response(REVERT_TOOL, json.dumps({"op_ids": op_ids, "reason": "that was wrong"}),
                                     tool_call_id=call_id)


def _overwrites(plan: RevertPlan) -> dict[str, LaterChange]:
    return {key: kind for op in plan.operations for a in op.actions for key, kind in a.overwrites.items()}


# ------------------------------------------------------------------ retries


@pytest.mark.asyncio
@pytest.mark.parametrize("edited", [False, True], ids=["untouched", "edited"])
@pytest.mark.parametrize("where", ["workspace", "outside", "environment"])
async def test_a_retry_compares_what_is_left_with_the_call_that_still_has_to_go_back(
        tmp_path, runner, monkeypatch, where, edited):
    """#2 changed the target after #1. The first revert put #2's part back but not #1's; on the retry
    only #1's action is left, so the target must hold what #1 left, not what #2 left."""
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "outside" / "settings.txt"
    outside.parent.mkdir()
    if where == "workspace":
        (ws / "a.txt").write_text("orig")
        first, second = bash("printf v1 > a.txt", "c1"), bash("printf v2 > a.txt && printf x > b.txt", "c2")
    elif where == "outside":
        outside.write_text("orig")
        first = bash(f"printf v1 > {outside}", "c1", external=[str(outside)])
        second = bash(f"printf v2 > {outside} && printf x > b.txt", "c2", external=[str(outside)])
    else:
        python = _venv(ws, {})
        first = bash(".venv/bin/python -m pip install x==1", "c1")
        second = bash(".venv/bin/python -m pip install x==2 && printf x > b.txt", "c2")
    um = manager(tmp_path)
    llm = MockLLMModel()
    rounds_of(llm, [first], [second])
    with scripted(llm):
        ag = agent(ws, um)
        await run(ag, "first", "s1")
        await run(ag, "second", "s1")

    # The first revert: #2's b.txt and #1's part fail; #2's part of the target goes back.
    faults = [{"b.txt"}, {"a.txt"}]
    apply = WorkspaceSnapshot.apply

    def faulty(snapshot, wanted, *, modes=None):
        fail = faults.pop(0) & wanted.keys() if faults else set()
        report = apply(snapshot, {k: v for k, v in wanted.items() if k not in fail}, modes=modes)
        for path in fail:
            report.errors[path] = "disk busy"
            report.failed.append(path)
        return report

    put_back, restore_env, calls = revert_manager_module.put_back, um._restore_env, []

    def put_back_once(*args):  # #2's copy goes back, #1's does not.
        calls.append(args)
        return (EffectOutcome.FAILED, "disk busy") if len(calls) == 2 else put_back(*args)

    async def restore_env_once(*args):
        calls.append(args)
        return "pip is busy" if len(calls) == 2 else await restore_env(*args)

    with monkeypatch.context() as fault:
        fault.setattr(WorkspaceSnapshot, "apply", faulty)
        fault.setattr(revert_manager_module, "put_back", put_back_once)
        fault.setattr(um, "_restore_env", restore_env_once)
        plan = await um.plan_revert("s1", [1])
        result = await um.apply_revert(RevertApproval(plan_id=plan.plan_id))
    assert result.status == RevertStatus.PARTIAL
    if where == "workspace":
        assert (ws / "a.txt").read_text() == "v1"
    elif where == "outside":
        assert outside.read_text() == "v1"
    else:
        assert list_packages(ws / ".venv") == {"x": "1"}

    if edited:  # Someone changes the target after the partial revert.
        if where == "workspace":
            (ws / "a.txt").write_text("mine")
        elif where == "outside":
            outside.write_text("mine")
        else:
            subprocess.run([str(python), "-m", "pip", "install", "x==3"], check=True)
    plan = await um.plan_revert("s1", [1])
    assert sorted(op.op_id for op in plan.operations) == [1, 2], "#2 still has b.txt to delete"
    if where == "workspace":
        key = "a.txt"
    elif where == "outside":
        key = str(outside)
    else:
        [env] = (await um._revert_store().ops("s1"))[0].packages_before
        key = f"{env}::x"
    assert _overwrites(plan) == ({key: LaterChange.CHANGED} if edited else {})


# -------------------------------------------------------------- running it


@pytest.mark.asyncio
async def test_a_confirmed_revert_runs_to_its_end_and_reports_even_when_cancelled_twice(tmp_path, monkeypatch):
    events = []
    um = RevertManager(storage_dir=tmp_path, on_event=events.append)
    await _command_op(um)
    entered, resume = asyncio.Event(), asyncio.Event()

    async def slow_command(*_args):
        entered.set()
        await resume.wait()
        return EffectOutcome.REVERTED, ""

    monkeypatch.setattr(um, "_run_command", slow_command)
    plan = await um.plan_revert("s1", [1])
    applying = asyncio.create_task(um.apply_revert(RevertApproval(plan_id=plan.plan_id)))
    await asyncio.wait_for(entered.wait(), 5)
    applying.cancel()
    await asyncio.sleep(0)
    applying.cancel()  # A host shutting down may cancel again while the first cancellation waits.
    await asyncio.sleep(0)
    resume.set()
    with pytest.raises(asyncio.CancelledError):
        await applying
    stored = await um._revert_store().get_plan(plan.plan_id)
    assert stored.status == RevertStatus.COMPLETED
    assert [e.kind for e in events] == [RevertEventKind.REVERT_APPLIED]


@pytest.mark.asyncio
async def test_a_running_revert_is_listed_as_running_and_cannot_be_planned(tmp_path, monkeypatch):
    um = RevertManager(storage_dir=tmp_path)
    await _command_op(um)
    entered, resume = asyncio.Event(), asyncio.Event()

    async def slow_command(*_args):
        entered.set()
        await resume.wait()
        return EffectOutcome.REVERTED, ""

    monkeypatch.setattr(um, "_run_command", slow_command)
    plan = await um.plan_revert("s1", [1])
    applying = asyncio.create_task(um.apply_revert(RevertApproval(plan_id=plan.plan_id)))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        [record] = [r for r in await um._revert_store().ops("s1") if r.revert_of]
        view = um._view("s1", record)
        assert not view.interrupted and STILL_RUNNING in view.reason
        with pytest.raises(BaseError, match=f"#{view.op_id} {STILL_RUNNING}"):
            await um._build_plan("s1", [view.op_id], Initiator.MODEL, "")
    finally:
        resume.set()
        await applying


@pytest.mark.asyncio
async def test_a_revert_that_stopped_half_way_is_reported_once(tmp_path):
    um = RevertManager(storage_dir=tmp_path)
    store = um._revert_store()
    await _command_op(um)
    # What a process that ended in the middle of reverting #1 leaves behind.
    plan = await um.plan_revert("s1", [1])
    revert_op = OperationRecord(session_id="s1", workspace_key=um._workspace_key, op_id=await store.next_op_id("s1"),
                                round=1, tool_name="revert", status=OpStatus.INTENDED, revert_of=[1])
    await store.put_op(revert_op)
    plan.status, plan.revert_op_id = RevertStatus.APPLYING, revert_op.op_id
    await store.put_plan(plan)

    restarted = RevertManager(storage_dir=tmp_path)
    restarted._language = "en"  # Set from the agent on attach.
    for _ in range(2):
        await restarted.begin_round(_session(), None, "next")
        await restarted.end_round(_session())
    store = restarted._revert_store()
    notes = [text for note_id, text in await store.pending_notes("s1") if note_id == "interrupted-revert-2"]
    assert notes == ["The revert of #1 (#2) stopped before it finished, so part of it may have run; "
                     "check the files it covers before relying on them."]
    assert (await store.get_op("s1", 2)).status == OpStatus.FAILED
    assert (await store.get_plan(plan.plan_id)).status == RevertStatus.PARTIAL
    [view] = [op for r in await restarted.list_rounds("s1") for op in r.operations if op.op_id == 2]
    assert not view.interrupted


# ------------------------------------------------------------------ rounds


@pytest.mark.asyncio
async def test_a_resumed_round_goes_on_with_the_round_it_paused(tmp_path):
    um = RevertManager(storage_dir=tmp_path)
    store = um._revert_store()
    await um.begin_round(_session(), None, "make the report")
    await um.end_round(_session())
    await um.begin_round(_session(), None, InteractiveInput())  # The answer to an interrupt.
    assert await store.current_round("s1") == 1 and (await store.get_round("s1", 1)).ended_at is None
    await um.end_round(_session())
    await um.begin_round(_session(), None, "next")
    await um.end_round(_session())
    assert [r.query for r in await store.rounds("s1")] == ["make the report", "next"]


@pytest.mark.asyncio
async def test_a_person_reverts_only_when_no_round_of_the_session_runs(tmp_path):
    um = RevertManager(storage_dir=tmp_path)
    await _command_op(um)
    await um.begin_round(_session(), None, "one")
    await um.begin_round(_session(), None, "two")
    await um.end_round(_session())
    with pytest.raises(BaseError, match="the agent is running"):
        await um.plan_revert("s1", [1])
    await um.end_round(_session())
    assert (await um.plan_revert("s1", [1])).selected == [1]


@pytest.mark.asyncio
async def test_a_round_refused_the_workspace_counts_as_running_and_events_go_out_after_the_lock(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    seen = []

    async def listener(event):  # A host refreshing its panel asks the manager again.
        try:
            await second.plan_revert("s2", [1])
        except BaseError as exc:
            seen.append((event.kind, str(exc)))

    first = RevertManager(storage_dir=tmp_path / "revert")
    second = RevertManager(storage_dir=tmp_path / "revert", on_event=listener)
    for um in (first, second):
        um.bind_workspace(ws, sandboxed=False)
    await first.begin_round(_session("s1"), None, "first")
    await asyncio.wait_for(second.begin_round(_session("s2"), None, "second"), 5)
    await first.end_round(_session("s1"))
    assert first.release_session("s1")
    with pytest.raises(BaseError, match="the agent is running"):  # Its round runs, unrecorded.
        await second.plan_revert("s2", [1])
    await second.end_round(_session("s2"))
    await asyncio.wait_for(second.begin_round(_session("s2"), None, "third"), 5)
    await second.end_round(_session("s2"))
    lock_events = [(kind, error) for kind, error in seen if kind != RevertEventKind.ROUND_READY]
    assert [kind for kind, _ in lock_events] == [RevertEventKind.UNAVAILABLE, RevertEventKind.AVAILABLE]
    assert all("the agent is running" in error for _, error in lock_events)


# ------------------------------------------------------------------- planning


def test_the_object_index_answers_as_comparing_every_pair():
    keys = {  # Keys as records hold them: workspace paths are relative, outside paths absolute.
        ChangeKind.PATH: ["a", "a/b", "a/b/c", "ab", ".venv", ".venv/lib", "node_modules", "node_modules/y"],
        ChangeKind.EXTERNAL: ["/", "/etc", "/etc/x", "/etcx", "/home/u/.npmrc"],
        ChangeKind.ENVIRONMENT: [".venv", "a", "a/b", "node_modules"],
        ChangeKind.PACKAGE: [".venv::x", "a::x", "a/b::y", "node_modules::y"],
        ChangeKind.GLOBAL: ["pip::x", "npm::y"],
        ChangeKind.PROCESS: ["receipt-1", "command:1"],
    }
    generator = random.Random(7)

    def pick():
        kind = generator.choice(list(keys))
        return kind, generator.choice(keys[kind])

    mismatches = []
    for _ in range(3000):
        objs = {pick() for _ in range(generator.randint(0, 4))}
        obj = pick()
        index = planning.ObjectIndex(objs)
        expected = any(planning.related(mine, obj) for mine in objs)
        if index.touches(obj) != expected or expected != any(planning.related(obj, mine) for mine in objs):
            mismatches.append((objs, obj))
    assert mismatches == []


# --------------------------------------------------- the model's confirmation


def _ctx(answer=None, *, carried=False, request=None, call_id="u1"):
    extra = {}
    if answer is not None:
        own = RevertConfirmRail(None)
        extra[RESUME_INTERRUPT_ANSWERS_KEY] = {call_id: {own.interrupt_owner: InterruptAnswer(
            owner=own.interrupt_owner, kind="", value=answer, request=request, carried=carried)}}
    return SimpleNamespace(session=_session(), extra=extra)


def _call(call_id="u1"):
    return SimpleNamespace(id=call_id, name=REVERT_TOOL, arguments=json.dumps({"op_ids": [1], "reason": "wrong"}))


@pytest.mark.asyncio
async def test_the_confirmation_reads_its_plan_from_the_answered_request(tmp_path):
    um = RevertManager(storage_dir=tmp_path)
    await _command_op(um)
    asked = await RevertConfirmRail(um).resolve_interrupt(_ctx(), _call(), None)
    assert isinstance(asked, InterruptResult)
    plan_id = asked.request.metadata["revert_plan"]["plan_id"]

    rebuilt = RevertConfirmRail(um)  # As after a restart between pause and resume.
    approved = await rebuilt.resolve_interrupt(_ctx(APPROVE, request=asked.request), _call(), APPROVE)
    assert isinstance(approved, ApproveResult) and json.loads(approved.new_args)[PLAN_ARG] == plan_id
    again = await rebuilt.resolve_interrupt(_ctx(APPROVE, carried=True, request=asked.request), _call(), APPROVE)
    assert isinstance(again, ApproveResult), "another rail paused the call after this answer"

    declined = await RevertConfirmRail(um).resolve_interrupt(_ctx(), _call("u2"), None)
    no = {"approved": False, "feedback": "keep it"}
    for carried in (False, True):
        result = await rebuilt.resolve_interrupt(_ctx(no, carried=carried, request=declined.request, call_id="u2"),
                                                 _call("u2"), no)
        assert isinstance(result, RejectResult) and "keep it" in result.tool_result
    assert (await um._revert_store().get_plan(declined.request.metadata["revert_plan"]["plan_id"])).status \
        == RevertStatus.DECLINED


@pytest.mark.asyncio
async def test_a_second_confirmation_on_the_revert_call_keeps_the_persons_approval(tmp_path, runner):
    ws = tmp_path / "ws"
    ws.mkdir()
    um = manager(tmp_path)
    ag = agent(ws, um, rails=[ConfirmInterruptRail(tool_names=[REVERT_TOOL])])
    with scripted(model(bash("printf made > made.txt", "c1"), _revert_call([1]))):
        [(call_id, request)] = pending(await run(ag, "make it, then revert it", "s1"))
        assert "revert_plan" in request.metadata
        [(again, other)] = pending(await run(ag, by_call_id(call_id, APPROVE), "s1"))
        assert again == call_id and "revert_plan" not in other.metadata
        await run(ag, by_call_id(call_id, APPROVE), "s1")
    assert not (ws / "made.txt").exists()
    assert [r.round for r in await um.list_rounds("s1")] == [1], "the resumes went on with the paused round"


def test_the_answer_schema_offers_no_way_to_remember_the_answer():
    schema = RevertConfirmRail(None).request.payload_schema
    assert "cancelled_actions" in schema["properties"]
    assert not {"auto_confirm", "persist_allow"} & schema["properties"].keys()
    assert RevertConfirmPayload.model_validate(APPROVE).approved, "hosts that send auto_confirm=False still work"


@pytest.mark.asyncio
async def test_the_model_tool_runs_only_model_plans_of_its_own_session(tmp_path, monkeypatch):
    um = RevertManager(storage_dir=tmp_path)
    monkeypatch.setattr(um, "_run_command", AsyncMock(return_value=(EffectOutcome.REVERTED, "")))
    await _command_op(um)
    tool = RevertOperationsTool(um, language="en")
    human = await um.plan_revert("s1", [1])
    with pytest.raises(BaseError, match="not waiting for confirmation"):
        await tool.invoke({PLAN_ARG: human.plan_id}, session=_session("s1"))
    model_plan = await um.plan_revert("s1", [1], initiator=Initiator.MODEL)
    with pytest.raises(BaseError, match="not waiting for confirmation"):
        await tool.invoke({PLAN_ARG: model_plan.plan_id}, session=_session("s2"))
    result = await tool.invoke({PLAN_ARG: model_plan.plan_id}, session=_session("s1"))
    assert result["status"] == "completed"
    assert (await um._revert_store().get_plan(human.plan_id)).status == RevertStatus.PLANNED
