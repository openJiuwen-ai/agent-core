# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Cron jobs a call created, reverted by deleting them.

- The delete counts as done only when the cron backend confirmed it. A backend that
  only submitted it leaves the operation unconfirmed and revertible; one that did not
  delete the job, or returned ``False``, fails the revert. A lost reply after dispatch leaves the result unknown.
- The unified ``cron`` tool is declared by its action: ``add`` is reverted like
  ``cron_create_job``, a read is neither recorded nor listed, and the other actions
  cannot be reverted, each with its own reason.
"""
from __future__ import annotations

import json

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.harness.revert import ActionKind, EffectOutcome, RevertStatus
from openjiuwen.harness.revert.effects import (
    CRON_DELETED,
    DeclarationTable,
    EffectCategory,
    EffectDeclaration,
    revert_outcome,
)
from openjiuwen.harness.revert.tool import render_rounds
from openjiuwen.harness.tools.cron import create_cron_tools, delete_receipt
from tests.unit_tests.fixtures.deep_agent_interrupts import run, scripted
from tests.unit_tests.harness.revert.support import (  # noqa: F401
    agent,
    calls,
    manager,
    model,
    ops,
    revert,
    rounds_of,
    runner,
)

JOB = {"name": "reminder", "cron_expr": "0 9 1 1 *", "timezone": "Asia/Singapore", "description": "test",
       "targets": "web", "enabled": False}


class _Backend:
    """A cron backend whose delete answers as ``answers[name]`` says: a value to return, or ``"raise"``."""

    def __init__(self, answers: dict[str, object] | None = None):
        self.jobs: dict[str, dict] = {}
        self.answers = answers or {}
        self.deletes: list[str] = []

    async def create_job(self, params, *, context=None):
        job = {**params, "id": f"job-{params['name']}-{len(self.jobs) + len(self.deletes) + 1}"}
        self.jobs[job["id"]] = job
        return job

    async def list_jobs(self, *, include_disabled=True):
        return list(self.jobs.values())

    async def status(self):
        return {"job_count": len(self.jobs)}

    async def delete_job(self, job_id):
        self.deletes.append(job_id)
        answer = self.answers.get(self.jobs.get(job_id, {}).get("name"), True)
        if answer == "raise":
            raise RuntimeError("job not found")
        if answer is True:
            self.jobs.pop(job_id, None)
        return answer


def _create(name: str, call_id: str):
    return calls(("cron_create_job", {**JOB, "name": name}, call_id))


def _notes_in(request) -> list[str]:
    texts = [str(m.get("content") if isinstance(m, dict) else getattr(m, "content", "")) for m in request]
    return [text for text in texts if text.startswith(("[撤销]", "[Revert]"))]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["deleted", "pending", "not_deleted"])
async def test_both_cron_tools_return_the_detailed_delete_receipt(status):
    class ReceiptBackend(_Backend):
        async def delete_job(self, job_id):
            raise AssertionError("the tools should request the detailed receipt")

        async def delete_job_receipt(self, job_id):
            self.deletes.append(job_id)
            return {"status": status, "message": "gateway reply"}

    backend = ReceiptBackend({})
    tools = {tool.card.name: tool for tool in create_cron_tools(backend)}
    expected = {"job_id": "sample", "status": status, "deleted": status == "deleted", "message": "gateway reply"}
    assert await tools["cron_delete_job"].invoke({"job_id": "sample"}) == expected
    assert await tools["cron"].invoke({"action": "remove", "jobId": "sample"}) == expected
    assert backend.deletes == ["sample", "sample"]


def test_a_delete_receipt_says_whether_the_job_is_gone():
    assert delete_receipt("j", True) == {"job_id": "j", "status": "deleted", "deleted": True, "message": ""}
    assert delete_receipt("j", False)["status"] == "not_deleted"
    pending = delete_receipt("j", {"status": "pending", "message": "submitted"})
    assert pending == {"job_id": "j", "status": "pending", "deleted": False, "message": "submitted"}
    unknown = delete_receipt("j", {"ok": True})
    assert unknown["status"] == "pending" and not unknown["deleted"], "a receipt without a status is not confirmed"


def test_a_revert_result_is_read_by_its_check():
    assert revert_outcome("t", False, None)[0] == "failed", "a bare False is a failure, not a success"
    assert revert_outcome("t", {"success": False}, None)[0] == "failed"
    assert revert_outcome("t", True, None) == ("done", "")
    done = revert_outcome("cron_delete_job", {"status": "deleted", "message": "gone"}, CRON_DELETED)
    assert done == ("done", "status = deleted: gone")
    outcome, message = revert_outcome("cron_delete_job", {"status": "pending"}, CRON_DELETED)
    assert outcome == "pending" and "did not confirm" in message and "status = pending" in message
    assert revert_outcome("cron_delete_job", True, CRON_DELETED)[0] == "pending", "True alone is no receipt"
    outcome, message = revert_outcome("cron_delete_job", {"status": "not_deleted"}, CRON_DELETED)
    assert outcome == "failed" and "status = not_deleted" in message


@pytest.mark.asyncio
async def test_a_cron_delete_counts_as_done_only_when_the_backend_confirms_it(tmp_path, runner):
    ws = tmp_path / "ws"
    ws.mkdir()
    backend = _Backend({"declined": False, "submitted": {"status": "pending", "message": "awaiting gateway"},
                        "gone": "raise"})
    um = manager(tmp_path)
    llm = model()
    names = ["declined", "submitted", "confirmed", "gone"]
    rounds_of(llm, *[[_create(name, f"c{n}")] for n, name in enumerate(names, 1)], [])
    with scripted(llm):
        ag = agent(ws, um, tools=create_cron_tools(backend))
        for name in names:
            await run(ag, f"remind {name}", "s1")
    ids = {job["name"]: job_id for job_id, job in backend.jobs.items()}
    assert sorted(ids) == sorted(names)
    listed = {view.op_id: view for view in (await ops(um)).values()}
    assert all(listed[n].revertible and listed[n].revert == ["call cron_delete_job"] for n in (1, 2, 3, 4))

    # The backend said it did not delete the job: the revert failed, the job is still there.
    plan, result = await revert(um, [1])
    assert json.loads(plan.operations[0].actions[0].detail) == {"job_id": ids["declined"]}
    [action] = result.operations[0].actions
    assert action.outcome == EffectOutcome.FAILED and "status = not_deleted" in action.message
    assert result.status == RevertStatus.PARTIAL and not result.operations[0].reverted
    assert ids["declined"] in backend.jobs

    # Only submitted: not confirmed, the job may still be there, and the operation stays revertible.
    _, result = await revert(um, [2])
    [action] = result.operations[0].actions
    assert action.outcome == EffectOutcome.PENDING and "status = pending: awaiting gateway" in action.message
    assert result.status == RevertStatus.PARTIAL and not result.operations[0].reverted
    assert f'已提交、尚未确认：执行 cron_delete_job {{"job_id": "{ids["submitted"]}"}}' in result.note
    assert "整体结果：部分完成（有撤销已提交、尚未确认）" in result.note
    assert ids["submitted"] in backend.jobs
    again = {view.op_id: view for view in (await ops(um)).values()}[2]
    assert again.revertible and again.reverted_by is None, "it can be tried again"

    # Confirmed: done, and the job is gone.
    _, result = await revert(um, [3])
    [action] = result.operations[0].actions
    assert action.outcome == EffectOutcome.REVERTED and action.message == "status = deleted"
    assert result.status == RevertStatus.COMPLETED and ids["confirmed"] not in backend.jobs
    assert f'已执行 cron_delete_job {{"job_id": "{ids["confirmed"]}"}}（status = deleted）' in result.note

    # A lost reply after dispatch leaves the actual delete outcome unknown.
    _, result = await revert(um, [4])
    [action] = result.operations[0].actions
    assert action.outcome == EffectOutcome.UNKNOWN and "raised RuntimeError: job not found" in action.message
    assert result.status == RevertStatus.PARTIAL and "执行结果未知，需人工核实：" in result.note
    unknown_note = result.note

    # The model hears about each in the next round, with the job id.
    rounds_of(llm, [])
    with scripted(llm):
        await run(ag, "next", "s1")
    notes = "\n".join(note for request in llm.call_history for note in _notes_in(request))
    assert ids["declined"] in notes and "没有完成" in notes and "status = not_deleted" in notes
    assert ids["submitted"] in notes and "已提交、尚未确认" in notes
    assert unknown_note in "\n".join(_notes_in(llm.call_history[-1]))


def test_the_unified_cron_tool_is_declared_by_its_action():
    table = DeclarationTable()
    for action in ("status", "list", "runs", "LIST"):
        call = table.for_call("cron", {"action": action})
        assert call.declaration.category == EffectCategory.NONE and not call.tracked, action
    add = table.for_call("cron", {"action": "add", "job": JOB})
    assert add.tracked and add.declaration.category == EffectCategory.REVERSIBLE
    assert (add.declaration.revert_tool, add.declaration.revert_args, add.declaration.revert_constants) == (
        "cron", {"jobId": "result.id"}, {"action": "remove"})
    assert add.declaration.revert_check == CRON_DELETED
    reasons = {}
    for action in ("update", "remove", "run", "wake", "explode"):
        call = table.for_call("cron", {"action": action, "jobId": "j"})
        assert call.tracked and call.declaration.category == EffectCategory.IRREVERSIBLE, action
        reasons[action] = call.detail
    assert "earlier settings were not recorded" in reasons["update"]
    assert "cannot be brought back" in reasons["remove"]
    assert "started a run" in reasons["run"] and "sent a message" in reasons["wake"]
    assert "unknown cron action 'explode'" in reasons["explode"]
    host = DeclarationTable({"cron": EffectDeclaration(category=EffectCategory.NONE)})
    assert host.for_call("cron", {"action": "add"}).declaration.category == EffectCategory.NONE, "a host entry wins"


@pytest.mark.asyncio
async def test_a_job_added_through_the_unified_tool_is_reverted_like_a_legacy_one(tmp_path, runner):
    ws = tmp_path / "ws"
    ws.mkdir()
    backend = _Backend()
    um = manager(tmp_path)
    llm = model()
    job = {**JOB, "name": "same"}
    rounds_of(llm, [calls(("cron_create_job", dict(job), "c1"))],
              [calls(("cron", {"action": "add", "job": dict(job)}, "c2"))],
              [calls(("cron", {"action": "list", "includeDisabled": True}, "c3"))],
              [calls(("cron", {"action": "status"}, "c4"))])
    with scripted(llm):
        ag = agent(ws, um, tools=create_cron_tools(backend))
        for query in ("legacy", "unified", "list", "status"):
            await run(ag, query, "s1")
    legacy_id, unified_id = sorted(backend.jobs)
    assert [job["name"] for job in backend.jobs.values()] == ["same", "same"], "same time and text, two jobs"

    views = [op for round_view in await um.list_rounds("s1") for op in round_view.operations]
    assert [(v.op_id, v.tool_name, v.revertible) for v in views] == [(2, "cron", True), (1, "cron_create_job", True)]
    assert views[0].revert == ["call cron"], "the reads are neither recorded nor listed"
    text = render_rounds(await um.list_rounds("s1"))
    assert "#3" not in text and '"action": "list"' not in text, "no operation for the reads"
    assert f"#2 cron: " in text and "revertible: call cron" in text
    assert len(await um._revert_store().ops("s1")) == 2

    plan, result = await revert(um, [2])
    [action] = plan.operations[0].actions
    assert action.kind == ActionKind.COMMAND and action.target == "cron"
    assert json.loads(action.detail) == {"action": "remove", "jobId": unified_id}
    assert result.status == RevertStatus.COMPLETED and backend.deletes == [unified_id]
    assert list(backend.jobs) == [legacy_id], "only the chosen job is deleted"

    _, result = await revert(um, [1])
    assert result.status == RevertStatus.COMPLETED and backend.jobs == {}


@pytest.mark.asyncio
async def test_a_cron_change_that_cannot_be_reverted_is_refused_with_its_reason(tmp_path, runner):
    ws = tmp_path / "ws"
    ws.mkdir()
    backend = _Backend()
    backend.jobs["job-x"] = {"id": "job-x", "name": "x"}  # Made before the session.
    um = manager(tmp_path)
    with scripted(model(calls(("cron", {"action": "remove", "jobId": "job-x"}, "c1")))):
        await run(agent(ws, um, tools=create_cron_tools(backend)), "remove", "s1")
    [view] = (await ops(um)).values()
    assert not view.revertible and "cannot be brought back" in view.reason
    with pytest.raises(BaseError) as refused:
        await um.plan_revert("s1", [1])
    assert "#1 cannot be reverted" in str(refused.value) and "cannot be brought back" in str(refused.value)
