# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Workspace files: what each call changed, revert, take-along, later edits, final reverts, restarts (V-01–V-06, V-09, V-12, V-16).

The example of the design: round 3 "make the report" runs ``gen.py``, which
creates report.md and changes data/a.csv; hello.txt is changed in two rounds.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.store.kv.in_memory_kv_store import InMemoryKVStore
from openjiuwen.core.foundation.tool import Tool, ToolCard
from openjiuwen.harness.revert import OpStatus, RevertApproval, RevertStatus
from openjiuwen.harness.revert.planning import INTERRUPTED
from openjiuwen.harness.revert.tool import LIST_TOOL
from tests.unit_tests.fixtures.deep_agent_interrupts import run, scripted, tool_results_seen
from tests.unit_tests.fixtures.mock_llm import create_tool_call_response
from tests.unit_tests.harness.revert.support import (  # noqa: F401
    agent,
    bash,
    calls,
    manager,
    messages_seen,
    model,
    ops,
    rounds_of,
    runner,
    revert,
)

GEN = "python3 -c \"open('report.md','w').write('report'); open('data/a.csv','w').write('B')\""


def _workspace(tmp_path):
    ws = tmp_path / "ws"
    (ws / "data").mkdir(parents=True)
    (ws / "data" / "a.csv").write_text("A")
    (ws / "hello.txt").write_text("hello")
    return ws


@pytest.mark.asyncio
async def test_a_round_lists_each_call_that_changed_something(tmp_path, runner):
    ws = _workspace(tmp_path)
    um = manager(tmp_path)
    llm = model(
        bash(GEN, "c1"),
        create_tool_call_response("read_file", json.dumps({"file_path": str(ws / "hello.txt")}), tool_call_id="c2"),
        bash("ls", "c3"),
        bash("git push origin main", "c4"),
    )
    with scripted(llm):
        await run(agent(ws, um), "make the report", "s1")

    [round_view] = await um.list_rounds("s1")
    assert round_view.query == "make the report"
    by_command = {op.args_summary: op for op in round_view.operations}
    assert set(by_command) == {GEN, "git push origin main"}, "reads and calls that changed nothing are not listed"
    gen = by_command[GEN]
    assert gen.revertible and gen.files == ["data/a.csv", "report.md"]
    assert gen.revert == ["write back data/a.csv", "delete report.md"]
    push = by_command["git push origin main"]
    assert not push.revertible and "git push" in push.reason, "an outward command is listed greyed with its reason"


@pytest.mark.asyncio
async def test_revert_puts_the_files_back_and_tells_the_model_next_round(tmp_path, runner):
    ws = _workspace(tmp_path)
    um = manager(tmp_path)
    ag = agent(ws, um)
    llm = model()
    rounds_of(llm, [bash(GEN, "c1")], [])
    with scripted(llm):
        await run(ag, "make the report", "s1")
        before_revert = len(messages_seen(llm))
        _, result = await revert(um, [1])
        await run(ag, "what is in a.csv?", "s1")

    assert result.status == RevertStatus.COMPLETED
    assert not (ws / "report.md").exists() and (ws / "data/a.csv").read_text() == "A"
    seen = messages_seen(llm)
    notes = [text for text in seen if text.startswith(("[撤销]", "[Revert]"))]
    assert len(notes) == 1 and "#1" in notes[0] and "report.md" in notes[0]
    assert seen.index(notes[0]) > before_revert - 1, "the note reaches the model in the next round"
    assert "make the report" in seen, "the conversation itself is kept: only a note is added"
    listed = await ops(um)
    assert listed[GEN].reverted_by == 2 and listed["#1"].revert_of == [1], "the revert is an operation of its own"


@pytest.mark.asyncio
async def test_changes_by_a_script_or_an_in_place_edit_are_found(tmp_path, runner):
    ws = _workspace(tmp_path)
    um = manager(tmp_path)
    edit = "python3 -c \"import pathlib; p=pathlib.Path('hello.txt'); p.write_text(p.read_text().upper())\""
    script = "mkdir -p out/deep && for i in 1 2 3; do echo $i > out/deep/f$i.txt; done && rm data/a.csv"
    with scripted(model(bash(edit, "c1"), bash(script, "c2"))):
        await run(agent(ws, um), "edit", "s1")
        assert (ws / "hello.txt").read_text() == "HELLO"
        listed = await ops(um)
        assert listed[script].files == ["data/a.csv", "out", "out/deep", "out/deep/f1.txt", "out/deep/f2.txt",
                                        "out/deep/f3.txt"]
        _, result = await revert(um, [1, 2])

    assert result.status == RevertStatus.COMPLETED
    assert (ws / "hello.txt").read_text() == "hello" and (ws / "data/a.csv").read_text() == "A"
    assert not (ws / "out").exists(), "directories the call created are removed too"


@pytest.mark.asyncio
async def test_reverting_an_older_change_takes_the_later_ones_on_the_same_file_along(tmp_path, runner):
    ws = _workspace(tmp_path)
    um = manager(tmp_path)
    ag = agent(ws, um)
    llm = model()
    rounds_of(llm, [bash("printf world > hello.txt", "c1")], [bash("printf 'world!!' > hello.txt", "c2")],
              [bash("printf x > other.txt", "c3")])
    with scripted(llm):
        for query in ("round 1", "round 2", "round 3"):
            await run(ag, query, "s1")
        plan = await um.plan_revert("s1", [1])
        result = await um.apply_revert(RevertApproval(plan_id=plan.plan_id))

    assert [(op.op_id, op.pulled_in) for op in plan.operations] == [(2, True), (1, False)], "newest first"
    assert result.status == RevertStatus.COMPLETED
    assert (ws / "hello.txt").read_text() == "hello"
    assert (ws / "other.txt").read_text() == "x", "an operation on another file stays"


@pytest.mark.asyncio
async def test_a_second_session_in_the_same_workspace_runs_without_revert(tmp_path, runner):
    ws = _workspace(tmp_path)
    um = manager(tmp_path)
    with scripted(model(bash("printf 1 > one.txt", "c1"))):
        await run(agent(ws, um), "first", "s1")
    with scripted(model(bash("printf 2 > two.txt", "c2"))):
        result = await run(agent(ws, um), "second", "s2")
    assert (ws / "two.txt").read_text() == "2", "the second session's round still runs"
    assert result.get("result_type") != "error"
    assert await um.list_rounds("s2") == [], "but nothing of it is recorded"
    assert um.release_session("s1")
    with scripted(model(bash("printf 3 > three.txt", "c3"))):
        await run(agent(ws, um), "third", "s2")
    assert [op.files for r in await um.list_rounds("s2") for op in r.operations] == [["three.txt"]]


@pytest.mark.asyncio
async def test_a_revert_is_final(tmp_path, runner):
    ws = _workspace(tmp_path)
    um = manager(tmp_path)
    with scripted(model(bash(GEN, "c1"))):
        await run(agent(ws, um), "make the report", "s1")
    await revert(um, [1])
    assert not (ws / "report.md").exists()

    listed = {op.op_id: op for round_view in await um.list_rounds("s1") for op in round_view.operations}
    assert listed[1].reverted_by == 2 and listed[2].revert_of == [1]
    assert sorted(listed[2].files) == ["data/a.csv", "report.md"], "the list shows what the revert put back"
    assert not listed[2].revertible and "a revert cannot be reverted" in listed[2].reason
    with pytest.raises(BaseError, match="a revert cannot be reverted"):
        await um.plan_revert("s1", [2])
    assert not (ws / "report.md").exists() and (ws / "data/a.csv").read_text() == "A"


@pytest.mark.asyncio
async def test_an_earlier_operation_is_reverted_without_taking_a_later_revert_along(tmp_path, runner):
    ws = _workspace(tmp_path)
    um = manager(tmp_path)
    with scripted(model()) as llm:
        rounds_of(llm, [bash("printf 1 > hello.txt", "c1")], [bash("printf 2 > hello.txt", "c2")])
        await run(agent(ws, um), "first", "s1")
        await run(agent(ws, um), "second", "s1")
    await revert(um, [2])  # #3 puts back what #1 left.
    assert (ws / "hello.txt").read_text() == "1"

    plan, result = await revert(um, [1])
    assert [op.op_id for op in plan.operations] == [1], "the revert #3 is neither taken along nor run backwards"
    assert plan.changed_after == [] and result.status == RevertStatus.COMPLETED
    assert (ws / "hello.txt").read_text() == "hello"


@pytest.mark.asyncio
async def test_writing_calls_of_one_step_run_one_at_a_time(tmp_path, runner):
    ws = _workspace(tmp_path)
    um = manager(tmp_path)
    slow = {"command": "sleep 0.5; printf a > a.txt", "side_effect": "none"}
    fast = {"command": "printf b > b.txt", "side_effect": "none"}
    with scripted(model(calls(("bash", slow, "c1"), ("bash", fast, "c2")))):
        await run(agent(ws, um), "both", "s1")

    listed = await ops(um)
    assert listed[slow["command"]].files == ["a.txt"] and listed[fast["command"]].files == ["b.txt"]


class _RevertWhileRunning(Tool):
    """A tool that asks for a revert while its own round runs."""

    def __init__(self, revert_manager):
        super().__init__(ToolCard(id="try_revert", name="try_revert", description="try revert",
                                  input_params={"type": "object", "properties": {}}))
        self.revert_manager = revert_manager
        self.error = None

    async def invoke(self, inputs, **kwargs):
        try:
            await self.revert_manager.plan_revert("s1", [1])
        except BaseError as exc:
            self.error = str(exc)
        return {"ok": True}

    async def stream(self, inputs, **kwargs):
        yield await self.invoke(inputs, **kwargs)


@pytest.mark.asyncio
async def test_a_person_cannot_revert_while_the_round_runs(tmp_path, runner):
    ws = _workspace(tmp_path)
    um = manager(tmp_path)
    probe = _RevertWhileRunning(um)
    with scripted(model(bash(GEN, "c1"), create_tool_call_response("try_revert", "{}", tool_call_id="c2"))):
        await run(agent(ws, um, tools=[probe]), "go", "s1")
    assert probe.error is not None and "running" in probe.error
    assert (ws / "report.md").exists()


class _BrokenStore(InMemoryKVStore):
    async def set(self, key, value):
        if ":op:" in key:
            raise OSError("disk full")
        await super().set(key, value)


@pytest.mark.asyncio
async def test_a_call_that_cannot_be_recorded_does_not_run(tmp_path, runner):
    ws = _workspace(tmp_path)
    um = manager(tmp_path, kv_store=_BrokenStore())
    with scripted(model(bash("printf x > never.txt", "c1"))) as llm:
        await run(agent(ws, um), "go", "s1")
    assert not (ws / "never.txt").exists()
    assert any("could not record" in text for text in messages_seen(llm)), "the model is told why"


@pytest.mark.asyncio
async def test_records_survive_a_restart(tmp_path, runner):
    ws = _workspace(tmp_path)
    kv = InMemoryKVStore()
    um = manager(tmp_path, kv_store=kv)
    with scripted(model(bash(GEN, "c1"))):
        await run(agent(ws, um), "make the report", "s1")
    stale = (await um._revert_store().ops("s1"))[0].model_copy(update={"op_id": 7, "status": OpStatus.INTENDED})
    await um._revert_store().put_op(stale)  # A call whose process died before it finished.

    assert um.release_session("s1")  # A stopped worker releases its process and file locks.
    fresh = manager(tmp_path, kv_store=kv)
    agent(ws, fresh)  # Binds the workspace like the host does on start.
    with scripted(model()):
        await run(agent(ws, fresh), "hello again", "s1")
    listed = {op.op_id: op for round_view in await fresh.list_rounds("s1") for op in round_view.operations}
    assert listed[7].interrupted and listed[7].reason == INTERRUPTED and not listed[7].revertible
    _, result = await revert(fresh, [1])
    assert not (ws / "report.md").exists()
    # The stale copy shares #1's files, so it is taken along; what it changed is unknown, so it is only partly done.
    assert result.status == RevertStatus.PARTIAL and [op.op_id for op in result.operations if op.partial] == [7]


async def _until(check, timeout: float = 20.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not await check():
        assert asyncio.get_running_loop().time() < deadline, "timed out waiting"
        await asyncio.sleep(0.05)


def _write_then_wait(release: Path) -> str:
    """Writes two.txt, then waits for ``release``: a call stopped after its write, before it returns."""
    return f"printf two > two.txt; while [ ! -e {release} ]; do sleep 0.05; done"


@pytest.mark.asyncio
async def test_a_call_interrupted_by_a_restart_is_listed_but_not_reverted(tmp_path, runner):
    ws = _workspace(tmp_path)
    kv = InMemoryKVStore()
    um = manager(tmp_path, kv_store=kv)
    release = tmp_path / "release"  # Outside the workspace: not a change of any call.
    stuck = _write_then_wait(release)
    llm = model()
    rounds_of(llm, [bash("printf one > one.txt", "c1")], [bash(stuck, "c2")])
    ag = agent(ws, um)
    with scripted(llm):
        await run(ag, "write one", "s1")
        old_round = asyncio.create_task(run(ag, "write two", "s1"))

        async def written() -> bool:
            return (ws / "two.txt").exists() and any(r.op_id == 2 for r in await um._revert_store().ops("s1"))

        await _until(written)
        [record] = [r for r in await um._revert_store().ops("s1") if r.op_id == 2]
        assert record.status == OpStatus.INTENDED and record.changes == [] and record.completed_at is None
        running = (await ops(um))[stuck]
        assert not running.interrupted and "still running" in running.reason, "a running call is not interrupted"

        # The worker dies here: nothing more is stored for #2, and the system drops its hold on the workspace
        # (release_session refuses while the round runs).
        um._workspace_lock.release()
        fresh = manager(tmp_path, kv_store=kv)
        with scripted(model(create_tool_call_response(LIST_TOOL, "{}", tool_call_id="l1"))) as fresh_llm:
            await run(agent(ws, fresh), "hello again", "s1")

        by_round = {view.round: view for view in await fresh.list_rounds("s1")}
        [first] = by_round[1].operations
        assert first.op_id == 1 and first.revertible
        [lost] = by_round[2].operations
        assert (lost.op_id, lost.tool_name, lost.args_summary) == (2, "bash", stuck)
        assert lost.interrupted and not lost.revertible and lost.reason == INTERRUPTED
        assert lost.files == [] and lost.revert == [], "nothing is made up about what it changed"
        [(_, content)] = [r for r in tool_results_seen(fresh_llm, -1) if r[0] == "l1"]
        assert "#2 bash" in str(content) and INTERRUPTED in str(content), "the model sees it too"
        with pytest.raises(BaseError, match="#2 cannot be reverted"):
            await fresh.plan_revert("s1", [2])
        _, result = await revert(fresh, [1])
        assert result.status == RevertStatus.COMPLETED and not (ws / "one.txt").exists()
        assert (ws / "two.txt").read_text() == "two", "the interrupted call's file is left as it is"

        release.touch()
        await old_round


@pytest.mark.asyncio
async def test_a_call_cancelled_with_its_round_reads_as_interrupted(tmp_path, runner):
    ws = _workspace(tmp_path)
    um = manager(tmp_path)
    release = tmp_path / "release"
    stuck = _write_then_wait(release)
    with scripted(model(bash(stuck, "c1"))):
        round_task = asyncio.create_task(run(agent(ws, um), "write two", "s1"))

        async def written() -> bool:
            return (ws / "two.txt").exists() and stuck in await ops(um)

        await _until(written)
        assert not (await ops(um))[stuck].interrupted
        round_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await round_task
    release.touch()
    view = (await ops(um))[stuck]
    assert view.interrupted and view.reason == INTERRUPTED and not view.revertible, \
        "its after-call hooks never ran, but it no longer runs"


@pytest.mark.asyncio
async def test_a_call_that_fails_after_writing_is_recorded_as_failed_and_revertible(tmp_path, runner):
    ws = _workspace(tmp_path)
    um = manager(tmp_path)
    failing = "printf x > half.txt; exit 3"
    with scripted(model(bash(failing, "c1"))):
        await run(agent(ws, um), "try", "s1")
    view = (await ops(um))[failing]
    assert view.status == OpStatus.FAILED and not view.interrupted
    assert view.revertible and view.files == ["half.txt"], "what it changed before it failed is recorded"
    _, result = await revert(um, [view.op_id])
    assert result.status == RevertStatus.COMPLETED and not (ws / "half.txt").exists()


@pytest.mark.asyncio
async def test_a_call_paused_for_confirmation_is_recorded_once_when_it_runs(tmp_path, runner):
    from openjiuwen.harness.rails.interrupt.confirm_rail import ConfirmInterruptRail
    from tests.unit_tests.fixtures.deep_agent_interrupts import APPROVE, by_call_id, pending

    ws = _workspace(tmp_path)
    um = manager(tmp_path)
    ag = agent(ws, um, rails=[ConfirmInterruptRail(tool_names=["bash"])])
    with scripted(model(bash("printf x > asked.txt && git push", "c1", side_effect="irreversible"))):
        paused = await run(ag, "go", "s1")
        assert [call_id for call_id, _ in pending(paused)] == ["c1"]
        assert await ops(um) == {}, "a call waiting for a person has not changed anything yet"
        await run(ag, by_call_id("c1", APPROVE), "s1")

    assert (ws / "asked.txt").read_text() == "x"
    assert [view.files for view in (await ops(um)).values()] == [["asked.txt"]]


@pytest.mark.asyncio
async def test_a_plan_whose_files_changed_before_confirmation_is_refused(tmp_path, runner):
    ws = _workspace(tmp_path)
    um = manager(tmp_path)
    with scripted(model(bash(GEN, "c1"))):
        await run(agent(ws, um), "make the report", "s1")
    plan = await um.plan_revert("s1", [1])
    assert plan.changed_after == []
    (ws / "data/a.csv").write_text("edited while the confirmation was open")

    with pytest.raises(BaseError, match="changed since it was shown"):
        await um.apply_revert(RevertApproval(plan_id=plan.plan_id))
    assert (ws / "report.md").exists(), "nothing ran"
    again = await um.plan_revert("s1", [1])
    assert again.changed_after == ["data/a.csv"]


def test_an_approval_with_a_misspelled_field_is_refused():
    with pytest.raises(ValidationError, match="include_changed_paths"):
        RevertApproval(plan_id="p1", include_changed_paths=["data/a.csv"])
    with pytest.raises(ValidationError, match="cancelled_command_ids"):
        RevertApproval(plan_id="p1", cancelled_command_ids=["7:1"])
    approval = RevertApproval(plan_id="p1", cancelled_actions=["7:1"])
    assert approval.cancelled_actions == ["7:1"], "the person's choice is kept, not dropped"
