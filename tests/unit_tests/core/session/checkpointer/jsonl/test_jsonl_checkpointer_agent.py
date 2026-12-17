# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

import asyncio
from pathlib import Path

import pytest

from openjiuwen.core.common.constants.constant import INTERACTIVE_INPUT
from openjiuwen.core.session.checkpointer.jsonl import decode_line
from openjiuwen.core.session.checkpointer.jsonl.engine import SingleSessionJsonlEngine
from openjiuwen.core.session.checkpointer.jsonl.migration_markers import deletion_marker
from openjiuwen.core.session.checkpointer.step_storage import StepResume

pytestmark = pytest.mark.asyncio


def frames_of(cp, sid="s1", ns=None):
    """Decode the active segment independently of the checkpointer."""
    path = Path(cp.options.root) / f"{sid}.jsonl"
    if not path.exists():
        return []
    frames = []
    with open(path, "rb") as handle:
        for raw in handle:
            env = decode_line(raw)
            assert env is not None
            frames.append(env)
    return [f for f in frames if ns is None or f.ns == ns]


def ops(cp, sid="s1", ns="agent"):
    return [f.op for f in frames_of(cp, sid, ns)]


class TestStepLifecycle:
    async def test_new_session_restore_is_a_noop_and_writes_no_data(self, make_cp, kit):
        cp = make_cp()
        session = kit.agent_session()
        await cp.pre_agent_execute(session, None)
        assert kit.contents(session) == []
        assert frames_of(cp) == []
        assert cp.peek_agent_step_resume(session) is None

    async def test_steps_survive_restart_and_resume_is_derived(self, make_cp, kit):
        cp = make_cp()
        writer = kit.agent_session()
        await cp.pre_agent_execute(writer, None)
        assert cp.begin_agent_steps(writer) is None
        kit.set_msgs(writer, ["q", "a1"])
        await cp.save_agent_step(writer, 0, query="q")
        kit.set_msgs(writer, ["q", "a1", "a2"])
        await cp.save_agent_step(writer, 1, query="q")
        await cp.close()  # simulates the process going away

        restarted = make_cp()
        reader = kit.agent_session()
        await restarted.pre_agent_execute(reader, None)
        assert kit.contents(reader) == ["q", "a1", "a2"]
        assert restarted.peek_agent_step_resume(reader) == StepResume(iteration=1, query="q")
        # begin consumes it exactly once
        assert restarted.begin_agent_steps(reader) == StepResume(iteration=1, query="q")
        assert restarted.begin_agent_steps(reader) is None
        assert restarted.peek_agent_step_resume(reader) is None

    async def test_step_records_are_deltas_not_full_snapshots(self, make_cp, kit):
        cp = make_cp()
        session = kit.agent_session()
        await cp.pre_agent_execute(session, None)
        kit.set_msgs(session, ["q", "a1"])
        await cp.save_agent_step(session, 0, query="q")
        kit.set_msgs(session, ["q", "a1", "a2"])
        await cp.save_agent_step(session, 1, query="q")
        records = frames_of(cp, ns="agent")
        assert [r.op for r in records] == ["step", "step"]
        second_ctx = records[1].payload["context"]
        assert len(second_ctx) == 1 and second_ctx[0]["fields"]["kind"] == "append"
        assert [m["content"] for m in second_ctx[0]["fields"]["messages"]] == ["a2"]

    async def test_final_marks_idle_and_has_no_resume(self, make_cp, kit):
        cp = make_cp()
        session = kit.agent_session()
        await cp.pre_agent_execute(session, None)
        cp.begin_agent_steps(session)
        kit.set_msgs(session, ["q", "a"])
        await cp.save_agent_step(session, 0, query="q", final=True)
        await cp.close()

        restarted = make_cp()
        reader = kit.agent_session()
        await restarted.pre_agent_execute(reader, None)
        assert kit.contents(reader) == ["q", "a"]
        assert restarted.peek_agent_step_resume(reader) is None

    async def test_preserve_resume_keeps_last_step_record(self, make_cp, kit):
        """Soft-stop exhaustion keeps the resume point instead of finalizing."""
        cp = make_cp()
        session = kit.agent_session()
        await cp.pre_agent_execute(session, None)
        cp.begin_agent_steps(session)
        kit.set_msgs(session, ["q", "a"])
        await cp.save_agent_step(session, 0, query="q")

        await cp.end_agent_steps(session, interrupted=False, preserve_resume=True)

        assert cp.peek_agent_step_resume(session) == StepResume(iteration=0, query="q")
        await cp.close()

        restarted = make_cp()
        reader = kit.agent_session()
        await restarted.pre_agent_execute(reader, None)
        assert restarted.begin_agent_steps(reader) == StepResume(iteration=0, query="q")

    async def test_failed_append_keeps_baseline_so_next_record_covers_both_rounds(self, make_cp, kit, monkeypatch):
        cp = make_cp()
        session = kit.agent_session()
        await cp.pre_agent_execute(session, None)
        kit.set_msgs(session, ["q"])
        await cp.save_agent_step(session, 0, query="q")

        real_append = SingleSessionJsonlEngine.append
        calls = {"n": 0}

        async def flaky(self, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("disk full")
            return await real_append(self, *args, **kwargs)

        monkeypatch.setattr(SingleSessionJsonlEngine, "append", flaky)
        kit.set_msgs(session, ["q", "a1"])
        with pytest.raises(OSError, match="disk full"):
            await cp.save_agent_step(session, 1, query="q")
        kit.set_msgs(session, ["q", "a1", "a2"])
        await cp.save_agent_step(session, 2, query="q")
        monkeypatch.undo()
        await cp.close()

        restarted = make_cp()
        reader = kit.agent_session()
        await restarted.pre_agent_execute(reader, None)
        assert kit.contents(reader) == ["q", "a1", "a2"]  # no gap, no duplicate
        assert restarted.peek_agent_step_resume(reader) == StepResume(iteration=2, query="q")

    async def test_cancelled_save_never_leaves_disk_and_baseline_out_of_sync(self, make_cp, kit):
        cp = make_cp()
        session = kit.agent_session()
        await cp.pre_agent_execute(session, None)
        kit.set_msgs(session, ["q"])
        await cp.save_agent_step(session, 0, query="q")
        kit.set_msgs(session, ["q", "a1"])
        task = asyncio.ensure_future(cp.save_agent_step(session, 1, query="q"))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        kit.set_msgs(session, ["q", "a1", "a2"])
        await cp.save_agent_step(session, 2, query="q")
        await cp.close()

        restarted = make_cp()
        reader = kit.agent_session()
        await restarted.pre_agent_execute(reader, None)
        assert kit.contents(reader) == ["q", "a1", "a2"]

    async def test_agent_without_id_is_not_persistent_but_keeps_inputs(self, make_cp, kit):
        cp = make_cp()
        session = kit.agent_session(aid=None)
        await cp.pre_agent_execute(session, "hello")
        assert session.state().get(INTERACTIVE_INPUT) == ["hello"]  # inputs still reach the state
        await cp.save_agent_step(session, 0, query="q")
        await cp.end_agent_steps(session, interrupted=False)
        await cp.interrupt_agent_execute(session)
        await cp.post_agent_execute(session)
        assert cp.begin_agent_steps(session) is None
        assert not Path(cp.options.root).exists() or list(Path(cp.options.root).iterdir()) == []


class TestInterrupt:
    async def test_interrupt_writes_op_interrupt_and_restart_does_not_fabricate_events(self, make_cp, kit):
        cp = make_cp()
        session = kit.agent_session()
        await cp.pre_agent_execute(session, None)
        cp.begin_agent_steps(session)
        kit.set_msgs(session, ["q"])
        await cp.save_agent_step(session, 0, query="q")
        kit.set_msgs(session, ["q", "tool_call"])
        await cp.interrupt_agent_execute(session)
        assert ops(cp) == ["step", "interrupt"]
        before = (Path(cp.options.root) / "s1.jsonl").read_bytes()
        await cp.close()

        restarted = make_cp()
        reader = kit.agent_session()
        await restarted.pre_agent_execute(reader, None)
        assert kit.contents(reader) == ["q", "tool_call"]
        assert restarted.peek_agent_step_resume(reader) is None
        await restarted.close()
        assert (Path(cp.options.root) / "s1.jsonl").read_bytes() == before  # recovery alone appends nothing

    async def test_interrupt_without_prior_steps_still_records(self, make_cp, kit):
        cp = make_cp()
        session = kit.agent_session()
        kit.set_msgs(session, ["q"])
        await cp.pre_agent_execute(session, None)
        await cp.interrupt_agent_execute(session)
        assert ops(cp) == ["interrupt"]

    async def test_repeated_interrupt_is_not_duplicated(self, make_cp, kit):
        cp = make_cp()
        session = kit.agent_session()
        await cp.pre_agent_execute(session, None)
        kit.set_msgs(session, ["q"])
        await cp.interrupt_agent_execute(session)
        await cp.interrupt_agent_execute(session)
        assert ops(cp) == ["interrupt"]

    async def test_post_after_interrupt_appends_only_when_state_changed(self, make_cp, kit):
        cp = make_cp()
        session = kit.agent_session()
        await cp.pre_agent_execute(session, None)
        kit.set_msgs(session, ["q"])
        await cp.interrupt_agent_execute(session)
        await cp.post_agent_execute(session)  # nothing new since the interrupt record
        assert ops(cp) == ["interrupt"]
        kit.set_msgs(session, ["q", "after-interrupt"])
        await cp.post_agent_execute(session)
        assert ops(cp) == ["interrupt", "interrupt"]
        await cp.close()

        restarted = make_cp()
        reader = kit.agent_session()
        await restarted.pre_agent_execute(reader, None)
        assert kit.contents(reader) == ["q", "after-interrupt"]


class TestPostAgentExecute:
    async def test_direct_path_writes_upsert_and_restores(self, make_cp, kit):
        cp = make_cp()
        session = kit.agent_session()
        kit.set_msgs(session, ["early", "checkpoint"])
        await cp.post_agent_execute(session)
        assert ops(cp) == ["upsert"]
        await cp.close()

        restarted = make_cp()
        reader = kit.agent_session()
        await restarted.pre_agent_execute(reader, None)
        assert kit.contents(reader) == ["early", "checkpoint"]
        assert restarted.peek_agent_step_resume(reader) is None

    async def test_direct_path_without_changes_is_not_rewritten(self, make_cp, kit):
        cp = make_cp()
        session = kit.agent_session()
        kit.set_msgs(session, ["x"])
        await cp.post_agent_execute(session)
        await cp.post_agent_execute(session)
        assert ops(cp) == ["upsert"]
        kit.set_msgs(session, ["x", "y"])
        await cp.post_agent_execute(session)
        # an upsert leaves the entity idle, so a later change is a cheap delta, not another full snapshot
        assert ops(cp) == ["upsert", "final"]
        await cp.close()

        restarted = make_cp()
        reader = kit.agent_session()
        await restarted.pre_agent_execute(reader, None)
        assert kit.contents(reader) == ["x", "y"]

    async def test_final_then_post_without_diff_skips_redundant_write_and_keeps_history(self, make_cp, kit):
        cp = make_cp()
        session = kit.agent_session()
        await cp.pre_agent_execute(session, None)
        cp.begin_agent_steps(session)
        kit.set_msgs(session, ["q" * 5000, "a1"])  # "big system prompt" stand-in
        await cp.save_agent_step(session, 0, query="q")
        kit.set_msgs(session, ["q" * 5000, "a1", "a2"])
        await cp.save_agent_step(session, 1, query="q", final=True)
        await cp.end_agent_steps(session, interrupted=False)
        size_before = (Path(cp.options.root) / "s1.jsonl").stat().st_size

        await cp.post_agent_execute(session)

        assert (Path(cp.options.root) / "s1.jsonl").stat().st_size == size_before  # nothing rewritten
        assert ops(cp) == ["step", "final"]  # history kept, no full-state upsert
        await cp.close()

    async def test_final_then_post_without_begin_end_also_skips(self, make_cp, kit):
        cp = make_cp()
        session = kit.agent_session()
        await cp.pre_agent_execute(session, None)
        kit.set_msgs(session, ["q", "a"])
        await cp.save_agent_step(session, 0, query="q", final=True)
        await cp.post_agent_execute(session)
        assert ops(cp) == ["final"]

    async def test_idle_with_new_changes_appends_a_final_delta_never_clears_history(self, make_cp, kit):
        cp = make_cp()
        session = kit.agent_session()
        await cp.pre_agent_execute(session, None)
        cp.begin_agent_steps(session)
        kit.set_msgs(session, ["q"])
        await cp.save_agent_step(session, 0, query="q")
        await cp.end_agent_steps(session, interrupted=False)
        kit.set_msgs(session, ["q", "late-change"])
        await cp.post_agent_execute(session)
        assert ops(cp) == ["step", "final", "final"]
        await cp.close()

        restarted = make_cp()
        reader = kit.agent_session()
        await restarted.pre_agent_execute(reader, None)
        assert kit.contents(reader) == ["q", "late-change"]
        assert restarted.peek_agent_step_resume(reader) is None

    async def test_mid_task_post_is_skipped(self, make_cp, kit):
        cp = make_cp()
        writer = kit.agent_session()
        await cp.pre_agent_execute(writer, None)
        cp.begin_agent_steps(writer)
        kit.set_msgs(writer, ["q", "a1"])
        await cp.save_agent_step(writer, 0, query="q")

        temp = kit.agent_session()
        await cp.pre_agent_execute(temp, None)
        kit.set_msgs(temp, ["q", "a1", "temporary"])
        await cp.post_agent_execute(temp)  # status active: must not persist the temporary state

        assert ops(cp) == ["step"]
        kit.set_msgs(writer, ["q", "a1", "a2"])
        await cp.save_agent_step(writer, 1, query="q")
        assert [d["fields"]["kind"] for d in frames_of(cp, ns="agent")[-1].payload["context"]] == ["append"]

    async def test_ordinary_io_failure_is_tolerated_with_a_warning(self, make_cp, kit, monkeypatch):
        cp = make_cp()
        session = kit.agent_session()
        kit.set_msgs(session, ["x"])

        async def boom(self, *args, **kwargs):
            raise OSError("disk full")

        monkeypatch.setattr(SingleSessionJsonlEngine, "append", boom)
        await cp.post_agent_execute(session)  # must not raise
        monkeypatch.undo()
        await cp.post_agent_execute(session)  # and a later call still persists
        assert ops(cp) == ["upsert"]


class TestMultiEntity:
    async def test_main_agent_and_skill_turbo_are_isolated(self, make_cp, kit):
        cp = make_cp()
        main = kit.agent_session(aid="card-1")
        turbo = kit.agent_session(aid="card-1__skill_turbo")
        await cp.pre_agent_execute(main, None)
        await cp.pre_agent_execute(turbo, None)
        cp.begin_agent_steps(main)
        cp.begin_agent_steps(turbo)

        kit.set_msgs(main, ["main-q", "main-a"])
        kit.set_msgs(turbo, ["turbo-q"])
        await cp.save_agent_step(main, 0, query="main-q")
        await cp.save_agent_step(turbo, 0, query="turbo-q")
        kit.set_msgs(main, ["main-q", "main-a", "main-b"])
        await cp.save_agent_step(main, 1, query="main-q")

        records = frames_of(cp, ns="agent")
        assert [(r.entity_id, r.op) for r in records] == [
            ("card-1", "step"),
            ("card-1__skill_turbo", "step"),
            ("card-1", "step"),
        ]
        await cp.close()

        restarted = make_cp()
        r_main, r_turbo = kit.agent_session(aid="card-1"), kit.agent_session(aid="card-1__skill_turbo")
        await restarted.pre_agent_execute(r_main, None)
        await restarted.pre_agent_execute(r_turbo, None)
        assert kit.contents(r_main) == ["main-q", "main-a", "main-b"]
        assert kit.contents(r_turbo) == ["turbo-q"]
        assert restarted.peek_agent_step_resume(r_main) == StepResume(1, "main-q")
        assert restarted.peek_agent_step_resume(r_turbo) == StepResume(0, "turbo-q")

    async def test_release_one_agent_leaves_the_other_untouched(self, make_cp, kit):
        cp = make_cp()
        main = kit.agent_session(aid="card-1")
        turbo = kit.agent_session(aid="card-1__skill_turbo")
        for session, text in ((main, "m"), (turbo, "t")):
            kit.set_msgs(session, [text])
            await cp.post_agent_execute(session)

        await cp.release("s1", "card-1__skill_turbo")
        assert ops(cp)[-1] == "clear"
        assert await cp.session_exists("s1") is True
        await cp.close()

        restarted = make_cp()
        r_main, r_turbo = kit.agent_session(aid="card-1"), kit.agent_session(aid="card-1__skill_turbo")
        await restarted.pre_agent_execute(r_main, None)
        await restarted.pre_agent_execute(r_turbo, None)
        assert kit.contents(r_main) == ["m"]
        assert kit.contents(r_turbo) == []
        await restarted.release("s1", "card-1")
        assert await restarted.session_exists("s1") is False  # every entity cleared (files still present)

    async def test_release_unknown_agent_or_session_writes_nothing(self, make_cp, kit):
        cp = make_cp()
        await cp.release("ghost", "agent-x")
        assert not Path(cp.options.root).exists() or list(Path(cp.options.root).iterdir()) == []
        session = kit.agent_session()
        kit.set_msgs(session, ["x"])
        await cp.post_agent_execute(session)
        n = len(frames_of(cp))
        await cp.release("s1", "never-existed")
        assert len(frames_of(cp)) == n

    @pytest.mark.parametrize("agent_id", ["agent-x", None])
    async def test_release_before_first_write_marks_external_legacy_deletion(self, make_cp, agent_id):
        cp = make_cp()
        cp.track_legacy_deletions()
        root = cp.options.root
        assert not root.exists()
        await cp.release("legacy", agent_id)
        assert deletion_marker(root, "legacy", agent_id).is_file()
        assert not (root / "legacy.jsonl").exists()

    async def test_re_saving_after_release_starts_from_an_empty_baseline(self, make_cp, kit):
        cp = make_cp()
        session = kit.agent_session()
        await cp.pre_agent_execute(session, None)
        kit.set_msgs(session, ["old"])
        await cp.save_agent_step(session, 0, query="q")
        await cp.release("s1", "agent-1")
        fresh = kit.agent_session()
        kit.set_msgs(fresh, ["new"])
        await cp.save_agent_step(fresh, 0, query="q2")
        await cp.close()

        restarted = make_cp()
        reader = kit.agent_session()
        await restarted.pre_agent_execute(reader, None)
        assert kit.contents(reader) == ["new"]
        assert restarted.peek_agent_step_resume(reader) == StepResume(0, "q2")
