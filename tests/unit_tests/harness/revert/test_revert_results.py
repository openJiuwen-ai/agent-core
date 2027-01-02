# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""What a revert reports when part of it stays, and how its note reaches the model.

- An operation taken along whose effect outside the workspace cannot be undone is only partly reverted.
- A note leaves the queue only once it is saved in the session's context, and is given once.
"""
from __future__ import annotations

import copy

import pytest

from openjiuwen.core.context_engine.context_engine import ContextEngine
from openjiuwen.core.foundation.store.kv.in_memory_kv_store import InMemoryKVStore
from openjiuwen.core.single_agent.agents.react_agent import ReActAgent
from openjiuwen.harness.revert import EffectOutcome, RevertApproval, RevertEventKind, RevertManager, RevertStatus
from openjiuwen.harness.revert.store import RevertStore
from tests.unit_tests.fixtures.deep_agent_interrupts import run, scripted
from tests.unit_tests.harness.revert.support import (  # noqa: F401
    agent,
    bash,
    manager,
    model,
    ops,
    rounds_of,
    runner,
    revert,
)


def _notes_in(request) -> list[str]:
    """The revert notes among the messages of one model request."""
    texts = [str(m.get("content") if isinstance(m, dict) else getattr(m, "content", "")) for m in request]
    return [text for text in texts if text.startswith(("[撤销]", "[Revert]"))]


def _cn(note: str) -> bool:
    return note.startswith("[撤销]")


@pytest.mark.asyncio
async def test_a_created_directory_left_empty_is_deleted_and_the_revert_completes(tmp_path, runner):
    ws = tmp_path / "ws"
    ws.mkdir()
    um = manager(tmp_path)
    with scripted(model(bash("mkdir -p reports && printf 'id,qty\\n' > reports/report.csv", "c1"))):
        await run(agent(ws, um), "make the report", "s1")
        _, result = await revert(um, [1])

    assert not (ws / "reports").exists()
    assert {a.outcome for a in result.operations[0].actions} == {EffectOutcome.REVERTED}
    assert result.status == RevertStatus.COMPLETED and not result.operations[0].partial


@pytest.mark.asyncio
async def test_a_call_taken_along_with_an_effect_outside_is_only_partly_reverted(tmp_path, runner):
    ws, outbox = tmp_path / "ws", tmp_path / "outbox.log"  # The outbox stands in for a notice service.
    ws.mkdir()
    (ws / "status.txt").write_text("pending\n")
    events = []

    async def on_event(event):
        events.append(event.kind)

    um = manager(tmp_path, on_event=on_event)
    ag = agent(ws, um)
    llm = model()
    ship = f"printf 'shipped\\n' > status.txt && echo 'A001 shipped' >> {outbox}"
    rounds_of(llm, [bash("printf 'packing\\n' > status.txt", "c1")],
              [bash(ship, "c2", side_effect="irreversible")], [])
    with scripted(llm):
        await run(ag, "pack it", "s1")
        await run(ag, "ship it", "s1")
        plan = await um.plan_revert("s1", [1])
        shown = [(op.op_id, op.pulled_in, op.pulled_by, op.shared, op.irreversible, bool(op.blockers))
                 for op in plan.operations]
        result = await um.apply_revert(RevertApproval(plan_id=plan.plan_id))
        await run(ag, "where is the order?", "s1")

    assert plan.selected == [1]
    assert shown == [(2, True, 1, ["status.txt"], True, True), (1, False, None, [], False, False)], \
        "before confirming: #2 is taken along for status.txt, and its outside effect cannot be undone"
    assert (ws / "status.txt").read_text() == "pending\n"
    assert outbox.read_text() == "A001 shipped\n", "the notice stays and is not sent again"
    by_id = {op.op_id: op for op in result.operations}
    assert by_id[1].reverted and not by_id[1].partial
    assert by_id[2].reverted and by_id[2].partial
    assert result.status == RevertStatus.PARTIAL
    assert RevertEventKind.REVERT_PARTIAL in events and RevertEventKind.REVERT_APPLIED not in events
    cn = _cn(result.note)
    assert ("部分撤销（连带：它在 #1 之后也改了 status.txt）" if cn
            else "partly reverted (taken along: it changed status.txt after #1)") in result.note
    assert ("仍然有效、撤不回：它在工作区外的效果" if cn
            else "still in effect, cannot be reverted: its effect outside the workspace") in result.note
    assert ("已写回 status.txt（回到 #1 之前的内容）" if cn else "wrote back status.txt (as before #1)") in result.note
    assert ("整体结果：部分完成" if cn else "Overall: partly done") in result.note
    [note] = _notes_in(llm.call_history[-1])
    assert note == result.note
    listed = await ops(um)
    assert listed[ship].reverted_partly and not listed["printf 'packing\\n' > status.txt"].reverted_partly


def _fail_once(monkeypatch, name: str, failures: list[str]):
    """Make ``ContextEngine.<name>`` raise once, as a broken context store would."""
    original = getattr(ContextEngine, name)

    async def failing(self, *args, **kwargs):
        if not failures:
            failures.append(name)
            raise RuntimeError(f"injected: {name} failed")
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(ContextEngine, name, failing)


@pytest.mark.asyncio
async def test_a_note_stays_queued_when_the_context_cannot_be_created_and_is_given_once(
    tmp_path, runner, monkeypatch,
):
    ws = tmp_path / "ws"
    ws.mkdir()
    um = manager(tmp_path, kv_store=InMemoryKVStore())
    llm = model()
    rounds_of(llm, [bash("echo x > note-loss.txt", "c1")], [], [])
    with scripted(llm):
        await run(agent(ws, um), "make it", "s1")
        _, result = await revert(um, [1])
        assert not (ws / "note-loss.txt").exists() and result.status == RevertStatus.COMPLETED
        assert len(await um._revert_store().pending_notes("s1")) == 1

        # A new agent has no context for the session yet: the round fails creating it, before the note is written.
        ag = agent(ws, um)
        failures: list[str] = []
        _fail_once(monkeypatch, "create_context", failures)
        calls_before = len(llm.call_history)
        with pytest.raises(Exception, match="injected: create_context failed"):
            await run(ag, "are you there?", "s1")
        assert failures == ["create_context"], "the fault fired"
        assert len(llm.call_history) == calls_before, "the failed round never reached the model"
        assert len(await um._revert_store().pending_notes("s1")) == 1, "the note is still queued"
        assert "s1" not in um._running, "the failed round is not left running: a person can still revert"

        await run(ag, "retry: is note-loss.txt there?", "s1")
        [note] = _notes_in(llm.call_history[-1])
        assert note == result.note and "note-loss.txt" in note
        assert await um._revert_store().pending_notes("s1") == [], "saved in the context: the queue is empty"

        await run(ag, "one more round", "s1")
        assert _notes_in(llm.call_history[-1]) == [note], "the history carries it once; it is not added again"


@pytest.mark.asyncio
async def test_a_note_survives_a_late_write_of_the_session_context_state(tmp_path, runner, monkeypatch):
    """A host may write back a context state taken before the round started, as WorkSwarm's checkpoint
    commit of the previous round does when it finishes late; the round then reloads that state."""
    ws = tmp_path / "ws"
    ws.mkdir()
    um = manager(tmp_path)
    ag = agent(ws, um)
    llm = model()
    rounds_of(llm, [bash("echo x > note-loss.txt", "c1")], [], [])
    taken, original_begin, original_init = [], RevertManager.begin_round, ReActAgent._init_context

    async def begin_round(self, session, deep_agent, query=None):
        taken.append(copy.deepcopy(session.get_state("context")))
        return await original_begin(self, session, deep_agent, query)

    async def init_context(self, session):
        if taken:
            session.update_state({"context": None})
            session.update_state({"context": taken.pop()})
        return await original_init(self, session)

    with scripted(llm):
        await run(ag, "make it", "s1")
        _, result = await revert(um, [1])
        monkeypatch.setattr(RevertManager, "begin_round", begin_round)
        monkeypatch.setattr(ReActAgent, "_init_context", init_context)
        await run(ag, "is note-loss.txt there?", "s1")
        assert _notes_in(llm.call_history[-1]) == [result.note], "the model gets the note in this round"
        assert await um._revert_store().pending_notes("s1") == []
        await run(ag, "one more round", "s1")
        assert _notes_in(llm.call_history[-1]) == [result.note], "kept in the history once"


@pytest.mark.asyncio
async def test_a_note_saved_but_not_taken_off_the_queue_is_not_added_twice(tmp_path, runner, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    um = manager(tmp_path)
    ag = agent(ws, um)
    llm = model()
    rounds_of(llm, [bash("echo x > note-loss.txt", "c1")], [], [])
    original = RevertStore.ack_notes
    failures: list[str] = []

    async def ack_notes(self, session_id, note_ids):
        if not failures:
            failures.append("ack_notes")
            raise RuntimeError("injected: ack_notes failed")
        return await original(self, session_id, note_ids)

    with scripted(llm):
        await run(ag, "make it", "s1")
        _, result = await revert(um, [1])
        monkeypatch.setattr(RevertStore, "ack_notes", ack_notes)
        with pytest.raises(Exception, match="injected: ack_notes failed"):
            await run(ag, "are you there?", "s1")
        assert len(await um._revert_store().pending_notes("s1")) == 1, "still queued, though already saved"

        await run(ag, "retry", "s1")
        assert _notes_in(llm.call_history[-1]) == [result.note], "found in the context by its id: not added twice"
        assert await um._revert_store().pending_notes("s1") == []


@pytest.mark.asyncio
async def test_a_note_added_before_a_failed_save_is_not_added_again(tmp_path, runner, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    um = manager(tmp_path)
    ag = agent(ws, um)
    llm = model()
    rounds_of(llm, [bash("echo x > note-loss.txt", "c1")], [], [])
    with scripted(llm):
        await run(ag, "make it", "s1")
        _, result = await revert(um, [1])
        failures: list[str] = []
        _fail_once(monkeypatch, "save_contexts", failures)
        with pytest.raises(Exception, match="injected: save_contexts failed"):
            await run(ag, "are you there?", "s1")
        assert failures == ["save_contexts"]
        assert len(await um._revert_store().pending_notes("s1")) == 1, "not saved, so still queued"

        await run(ag, "retry", "s1")
        assert _notes_in(llm.call_history[-1]) == [result.note], "already in the context: given once, not twice"
        assert await um._revert_store().pending_notes("s1") == []
