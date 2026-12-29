# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""Lifecycle, registration, rotation/snapshot equivalence, LRU pool, locking and E2E tests for JsonlCheckpointer."""

import asyncio
import threading
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from openjiuwen.core.graph.pregel import TASK_STATUS_INTERRUPT
from openjiuwen.core.graph.store import GraphState, PendingNode
from openjiuwen.core.runner.runner import Runner
from openjiuwen.core.runner.runner_config import DEFAULT_RUNNER_CONFIG, get_runner_config, set_runner_config
from openjiuwen.core.session import InteractiveInput, NodeSession
from openjiuwen.core.session.agent import create_agent_session
from openjiuwen.core.session.checkpointer import CheckpointerFactory
from openjiuwen.core.session.checkpointer.checkpointer import CheckpointerConfig
from openjiuwen.core.session.checkpointer.jsonl import (
    JsonlCheckpointer,
    JsonlCheckpointerOptions,
    SessionEngineBrokenError,
    SessionLockConflictError,
    SnapshotRequiredError,
    decode_line,
    resolve_session_files,
)
from openjiuwen.core.session.checkpointer.jsonl import checkpointer as checkpointer_module
from openjiuwen.core.session.checkpointer.jsonl import engine as engine_module
from openjiuwen.core.session.checkpointer.jsonl.checkpointer import _replay
from openjiuwen.core.session.checkpointer.jsonl.engine import DEFAULT_MAX_SEGMENT_BYTES, SingleSessionJsonlEngine
from openjiuwen.core.session.checkpointer.step_storage import StepResume
from openjiuwen.core.session.config.base import Config
from openjiuwen.core.session.internal.agent import AgentSession
from openjiuwen.core.session.internal.workflow import WorkflowSession
from tests.unit_tests.fixtures.mock_llm import (
    MockLLMModel,
    create_text_response,
    create_tool_call_response,
)
from tests.unit_tests.fixtures.step_resume_agent import make_step_agent

pytestmark = pytest.mark.asyncio


def _read_frames(path: Path):
    frames = []
    with open(path, "rb") as handle:
        for raw in handle:
            env = decode_line(raw)
            assert env is not None
            frames.append(env)
    return frames


def _wf_session(sid: str = "s1", wf_id: str = "wf-1") -> WorkflowSession:
    parent = AgentSession(session_id=sid, config=Config())
    return WorkflowSession(workflow_id=wf_id, parent=parent, session_id=sid)


def _graph_state(ns: str = "wf-1", step: int = 2) -> GraphState:
    return GraphState(
        ns=ns,
        step=step,
        channel_values={"count": step, "items": ["a", "b"]},
        pending_buffer=[],
        pending_node={"n1": PendingNode(node_name="n1", status="waiting", exception=[])},
        node_version={"n1": step},
    )


class _FakeClock:
    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest_asyncio.fixture
async def restore_default_checkpointer():
    original = CheckpointerFactory._default_checkpointer
    yield
    CheckpointerFactory.set_default_checkpointer(original)


async def test_preload_and_restore_timing_share_one_load(make_cp, kit, monkeypatch):
    events = []

    def record(event, **fields):
        events.append((event, fields))

    for module in ("checkpointer", "engine"):
        monkeypatch.setattr(f"openjiuwen.core.session.checkpointer.jsonl.{module}.emit_timing", record)
    cp = make_cp()
    try:
        await cp.preload_session("s1")
        await cp.pre_agent_execute(kit.agent_session(), None)
        assert [name for name, _ in events] == [
            "jsonl_preload_start", "jsonl_load_start", "jsonl_worker_start", "jsonl_paths_ready",
            "jsonl_writer_lock_acquired", "jsonl_active_scan_start", "jsonl_active_scan_end",
            "jsonl_archive_scan_start", "jsonl_worker_end", "jsonl_replay_start", "jsonl_replay_end", "jsonl_load_end",
            "jsonl_preload_end", "jsonl_restore_start", "jsonl_handle_ready", "jsonl_restore_end",
        ]
        assert all(fields["session_id"] == "s1" for _, fields in events)
        assert not dict(events)["jsonl_worker_end"]["from_archive"]
    finally:
        await cp.close()


async def test_preload_joins_normal_restore_and_preserves_history(make_cp, kit, monkeypatch):
    writer = make_cp()
    original = kit.agent_session()
    kit.set_msgs(original, ["prior"])
    await writer.post_agent_execute(original)
    await writer.close()
    cp = make_cp()
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    read = SingleSessionJsonlEngine._recover_sync
    reads = []

    def slow_read(engine):
        reads.append(engine)
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        return read(engine)

    monkeypatch.setattr(SingleSessionJsonlEngine, "_recover_sync", slow_read)
    warm = asyncio.create_task(cp.preload_session("s1"))
    await asyncio.wait_for(started.wait(), 5)
    restored = kit.agent_session()
    foreground = asyncio.create_task(cp.pre_agent_execute(restored, None))
    await asyncio.sleep(0)
    assert not foreground.done()
    release.set()
    await asyncio.gather(warm, foreground)
    assert len(reads) == 1
    assert kit.contents(restored) == ["prior"]
    with pytest.raises(ValueError):
        await cp.preload_session("../escape")


async def test_preload_shares_path_resolution_with_concurrent_readers(make_cp, monkeypatch):
    cp = make_cp()
    create = cp._new_engine
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    created = []

    def slow_create(sid):
        created.append(sid)
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return create(sid)

    monkeypatch.setattr(cp, "_new_engine", slow_create)
    tasks = [asyncio.create_task(cp.preload_session("s1")) for _ in range(8)]
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert cp._pool["s1"].users == len(tasks)
    finally:
        release.set()
        await asyncio.gather(*tasks)
    assert created == ["s1"]


async def test_worker_creates_engine_off_loop_and_preserves_context(make_cp, monkeypatch):
    from contextvars import ContextVar

    cp = make_cp()
    create = cp._new_engine
    binding = ContextVar("binding")
    binding.set("request")
    thread = threading.get_ident()
    calls = []

    def record(sid):
        calls.append((threading.get_ident() != thread, binding.get()))
        return create(sid)

    monkeypatch.setattr(cp, "_new_engine", record)
    try:
        await cp.preload_session("s1")
        assert calls == [(True, "request")]
    finally:
        await cp.close()


async def test_first_open_and_recovery_share_one_worker_dispatch(make_cp, monkeypatch):
    cp = make_cp()
    loop = asyncio.get_running_loop()
    run = loop.run_in_executor
    calls = []

    def counted(*args):
        calls.append(args)
        return run(*args)

    monkeypatch.setattr(loop, "run_in_executor", counted)
    preload = asyncio.create_task(cp.preload_session("s1"))
    await asyncio.sleep(0)
    assert len(calls) == 1
    await preload
    assert len(calls) == 1
    assert cp._pool["s1"].engine.is_open


async def test_new_reader_waits_for_cancelled_preload_to_unlock(make_cp, monkeypatch):
    cp = make_cp()
    opened, closing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    close = SingleSessionJsonlEngine.close

    loop = asyncio.get_running_loop()
    reading = threading.Event()
    read = SingleSessionJsonlEngine._recover_sync

    def blocked_read(engine):
        assert engine.is_open
        loop.call_soon_threadsafe(opened.set)
        assert reading.wait(5)
        return read(engine)

    async def blocked_close(engine):
        closing.set()
        await release.wait()
        await close(engine)

    with monkeypatch.context() as patcher:
        patcher.setattr(SingleSessionJsonlEngine, "_recover_sync", blocked_read)
        patcher.setattr(SingleSessionJsonlEngine, "close", blocked_close)
        first = asyncio.create_task(cp.preload_session("s1"))
        await asyncio.wait_for(opened.wait(), 5)
        first.cancel()
        await asyncio.sleep(0)
        first.cancel()
        await asyncio.sleep(0)
        assert not closing.is_set()
        reading.set()
        await asyncio.wait_for(closing.wait(), 5)
    retry = asyncio.create_task(cp.preload_session("s1"))
    try:
        await asyncio.sleep(0)
        assert cp._pool["s1"].retired and not retry.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    await asyncio.wait_for(retry, 5)
    assert cp._pool["s1"].loaded


async def test_preload_retries_after_construction_failure(make_cp, monkeypatch):
    cp = make_cp()
    with monkeypatch.context() as patcher:
        def fail(sid):
            raise PermissionError(sid)

        patcher.setattr(cp, "_new_engine", fail)
        with pytest.raises(PermissionError):
            await cp.preload_session("s1")
    assert "s1" not in cp._pool
    await cp.preload_session("s1")
    assert cp._pool["s1"].loaded


async def test_cancel_preload_releases_writer_lock(make_cp, monkeypatch):
    cp = make_cp()
    started = asyncio.Event()

    loop = asyncio.get_running_loop()
    release = threading.Event()
    read = SingleSessionJsonlEngine._recover_sync

    def block(engine):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        return read(engine)

    with monkeypatch.context() as patcher:
        patcher.setattr(SingleSessionJsonlEngine, "_recover_sync", block)
        task = asyncio.create_task(cp.preload_session("s1"))
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    await make_cp().preload_session("s1")


class TestOptionsAndRegistration:
    def test_from_conf_defaults_and_overrides(self, tmp_path):
        direct_opts = JsonlCheckpointerOptions(root=tmp_path)
        assert direct_opts.max_segment_bytes == 8 * 1024 * 1024
        opts = JsonlCheckpointerOptions.from_conf({"root": str(tmp_path)})
        assert opts.root == tmp_path
        assert opts.max_segment_bytes == 8 * 1024 * 1024
        assert opts.max_segment_bytes == DEFAULT_MAX_SEGMENT_BYTES
        assert opts.max_segment_events == 1000
        assert opts.fsync is True
        assert opts.max_open_handles == 128
        assert opts.idle_timeout_seconds == 300.0

        disabled_idle = JsonlCheckpointerOptions.from_conf(
            {
                "root": tmp_path,
                "max_segment_bytes": 4096,
                "max_segment_events": 10,
                "fsync": False,
                "max_open_handles": 4,
                "idle_timeout_seconds": 0,
            }
        )
        assert disabled_idle.max_segment_bytes == 4096
        assert disabled_idle.max_segment_events == 10
        assert disabled_idle.fsync is False
        assert disabled_idle.max_open_handles == 4
        assert disabled_idle.idle_timeout_seconds is None

        none_idle = JsonlCheckpointerOptions.from_conf({"root": tmp_path, "idle_timeout_seconds": None})
        assert none_idle.idle_timeout_seconds is None

    @pytest.mark.parametrize(
        "bad_conf",
        [
            None,
            "not-a-dict",
            {},
            {"root": ""},
            {"root": "   "},
            {"root": 123},
            {"root": "/tmp", "unknown_key": 1},
            {"root": "/tmp", "max_segment_bytes": 0},
            {"root": "/tmp", "max_segment_bytes": True},
            {"root": "/tmp", "max_segment_events": -5},
            {"root": "/tmp", "max_segment_events": False},
            {"root": "/tmp", "max_open_handles": 0},
            {"root": "/tmp", "fsync": "yes"},
            {"root": "/tmp", "idle_timeout_seconds": True},
            {"root": "/tmp", "idle_timeout_seconds": "10"},
        ],
    )
    def test_from_conf_rejects_invalid_values(self, bad_conf):
        with pytest.raises(ValueError):
            JsonlCheckpointerOptions.from_conf(bad_conf)

    def test_from_conf_rejects_file_as_root(self, tmp_path):
        not_a_dir = tmp_path / "file.txt"
        not_a_dir.write_text("x")
        with pytest.raises(ValueError, match="not a directory"):
            JsonlCheckpointerOptions.from_conf({"root": str(not_a_dir)})

    async def test_factory_create_auto_registers_jsonl(self, tmp_path):
        conf = CheckpointerConfig(
            type="jsonl",
            conf={"root": str(tmp_path / "cp"), "max_segment_bytes": 2048, "max_segment_events": 50, "fsync": False},
        )
        cp = await CheckpointerFactory.create(conf)
        try:
            assert isinstance(cp, JsonlCheckpointer)
            assert cp.options.max_segment_bytes == 2048
            assert cp.options.max_segment_events == 50
            assert cp.options.fsync is False
        finally:
            await cp.close()

    async def test_runner_start_initializes_jsonl_checkpointer(self, tmp_path, restore_default_checkpointer):
        old_cfg = get_runner_config()
        cfg = DEFAULT_RUNNER_CONFIG.model_copy(
            update={
                "checkpointer_config": CheckpointerConfig(
                    type="jsonl",
                    conf={"root": str(tmp_path / "runner_cp"), "fsync": False},
                )
            }
        )
        set_runner_config(cfg)
        try:
            started = await Runner.start()
            assert started is True
            cp = CheckpointerFactory.get_checkpointer()
            assert isinstance(cp, JsonlCheckpointer)
            assert cp.options.root == tmp_path / "runner_cp"
            await cp.close()
        finally:
            await Runner.stop()
            set_runner_config(old_cfg)


class TestRotationAndSnapshotEquivalence:
    async def test_event_threshold_rotation_and_snapshot_equivalence_across_all_domains(self, make_cp, kit):
        cp = make_cp(max_segment_events=4, max_segment_bytes=10**9)
        main = kit.agent_session(sid="s1", aid="card-1")
        turbo = kit.agent_session(sid="s1", aid="card-1__skill_turbo")
        team = kit.agent_session(sid="s1", team_id="team-1")
        wf = _wf_session(sid="s1", wf_id="wf-1")

        # 4 events across multiple domains fill the first segment.
        await cp.pre_agent_execute(main, None)
        cp.begin_agent_steps(main)
        kit.set_msgs(main, ["m0"])
        await cp.save_agent_step(main, 0, query="q-main")

        kit.set_msgs(turbo, ["t0"])
        await cp.post_agent_execute(turbo)

        team.state().update_global({"plan": ["p1", "p2"]})
        await cp.post_agent_team_execute(team)

        wf.state().update_and_commit_workflow_state({"wf_k": "wf_v"})
        await cp.graph_store().save("s1", "wf-1", _graph_state("wf-1", step=2))
        await cp.post_workflow_execute(wf, {TASK_STATUS_INTERRUPT: {"id": "n1"}}, None)

        # More writes after threshold trigger rotation with a multi-entity snapshot.
        kit.set_msgs(main, ["m0", "m1"])
        await cp.save_agent_step(main, 1, query="q-main")
        await cp.close()

        paths = resolve_session_files(cp.options.root, "s1")
        archives = paths.list_archives()
        assert len(archives) >= 1
        active_frames = _read_frames(paths.active)
        assert active_frames[0].op == "snapshot"

        # Compare state from latest segment alone vs full replay from archive(s) + active non-snapshot tail.
        all_non_snapshot = []
        for archive in archives:
            all_non_snapshot.extend(f for f in _read_frames(archive) if f.op != "snapshot")
        all_non_snapshot.extend(f for f in active_frames if f.op != "snapshot")

        from_full = _replay(all_non_snapshot)
        from_latest = _replay(active_frames)
        assert set(from_latest.keys()) == set(from_full.keys())
        for key in from_full:
            assert from_latest[key] == from_full[key]

        # And verify real recovery via a fresh checkpointer restores every domain identically.
        restarted = make_cp()
        r_main = kit.agent_session(sid="s1", aid="card-1")
        r_turbo = kit.agent_session(sid="s1", aid="card-1__skill_turbo")
        r_team = kit.agent_session(sid="s1", team_id="team-1")
        r_wf = _wf_session(sid="s1", wf_id="wf-1")

        await restarted.pre_agent_execute(r_main, None)
        await restarted.pre_agent_execute(r_turbo, None)
        await restarted.pre_agent_team_execute(r_team, None)
        user_input = InteractiveInput()
        user_input.update("n1", {"ok": True})
        await restarted.pre_workflow_execute(r_wf, user_input)

        assert kit.contents(r_main) == ["m0", "m1"]
        assert restarted.peek_agent_step_resume(r_main) == StepResume(iteration=1, query="q-main")
        assert kit.contents(r_turbo) == ["t0"]
        assert r_team.state().get_global("plan") == ["p1", "p2"]
        assert r_wf.state().get_workflow_state("wf_k") == "wf_v"
        assert (await restarted.graph_store().get("s1", "wf-1")).step == 2

    async def test_byte_threshold_rotation_and_large_snapshot_debounce(self, make_cp, kit):
        cp = make_cp(max_segment_bytes=1200, max_segment_events=1000)
        session = kit.agent_session()
        await cp.pre_agent_execute(session, None)
        kit.set_msgs(session, ["big-" + "x" * 2000])
        await cp.save_agent_step(session, 0, query="q")
        # Next write exceeds net byte threshold -> triggers first rotation with a >2000B snapshot.
        kit.set_msgs(session, ["big-" + "x" * 2000, "small-1"])
        await cp.save_agent_step(session, 1, query="q")
        paths = resolve_session_files(cp.options.root, "s1")
        assert len(paths.list_archives()) == 1
        assert paths.active.stat().st_size > 2000

        # Small increments after a >threshold snapshot must NOT trigger another rotation (net increment debounce).
        kit.set_msgs(session, ["big-" + "x" * 2000, "small-1", "s2"])
        await cp.save_agent_step(session, 2, query="q")
        assert len(paths.list_archives()) == 1

        # Once net increment since snapshot exceeds 1200B again, the next write triggers a second rotation.
        kit.set_msgs(session, ["big-" + "x" * 2000, "small-1", "s2", "y" * 1000])
        await cp.save_agent_step(session, 3, query="q")
        assert len(paths.list_archives()) == 1
        kit.set_msgs(session, ["big-" + "x" * 2000, "small-1", "s2", "y" * 1000, "s4"])
        await cp.save_agent_step(session, 4, query="q")
        assert len(paths.list_archives()) == 2

    async def test_post_agent_execute_without_diff_does_not_trigger_rotation(self, make_cp, kit):
        cp = make_cp(max_segment_events=1, max_segment_bytes=10**9)
        session = kit.agent_session()
        await cp.pre_agent_execute(session, None)
        cp.begin_agent_steps(session)
        kit.set_msgs(session, ["q", "a"])
        await cp.save_agent_step(session, 0, query="q", final=True)
        await cp.end_agent_steps(session, interrupted=False)

        paths = resolve_session_files(cp.options.root, "s1")
        assert paths.list_archives() == []
        size_before = paths.active.stat().st_size

        # Even though events_since_snapshot == 1 >= max_segment_events, no diff means zero disk write & no rotation.
        await cp.post_agent_execute(session)
        assert paths.list_archives() == []
        assert paths.active.stat().st_size == size_before

    async def test_archive_fallback_recovery_rewrites_snapshot_immediately(self, make_cp, kit):
        cp = make_cp(max_segment_events=2, max_segment_bytes=10**9)
        session = kit.agent_session()
        await cp.pre_agent_execute(session, None)
        kit.set_msgs(session, ["m0"])
        await cp.save_agent_step(session, 0, query="q")
        kit.set_msgs(session, ["m0", "m1"])
        await cp.save_agent_step(session, 1, query="q")
        kit.set_msgs(session, ["m0", "m1", "m2"])
        await cp.save_agent_step(session, 2, query="q")
        await cp.close()

        # Simulate crash between archive rename and snapshot_tmp replace: active segment is gone.
        paths = resolve_session_files(cp.options.root, "s1")
        assert len(paths.list_archives()) == 1
        paths.active.unlink()

        restarted = make_cp()
        reader = kit.agent_session()
        await restarted.pre_agent_execute(reader, None)
        assert kit.contents(reader) == ["m0", "m1"]
        # D1: new active segment must now exist and start with a fresh snapshot.
        assert paths.active.exists()
        assert _read_frames(paths.active)[0].op == "snapshot"

        # Subsequent writes succeed without SnapshotRequiredError.
        kit.set_msgs(reader, ["m0", "m1", "m2-rebuilt"])
        await restarted.save_agent_step(reader, 2, query="q", final=True)
        await restarted.close()

        verify = make_cp()
        final_reader = kit.agent_session()
        await verify.pre_agent_execute(final_reader, None)
        assert kit.contents(final_reader) == ["m0", "m1", "m2-rebuilt"]


class TestSessionExistsAndRelease:
    async def test_session_exists_is_readonly_and_handles_invalid_ids(self, make_cp, kit):
        cp = make_cp()
        assert await cp.session_exists("nonexistent") is False
        for bad in ("../evil", "CON", "a b", "", "中文", "a.b"):
            assert await cp.session_exists(bad) is False
        # Must not create root, .jsonl or .lock.
        assert not cp.options.root.exists()

        session = kit.agent_session()
        kit.set_msgs(session, ["hi"])
        await cp.post_agent_execute(session)
        await cp.close()

        probe = make_cp()
        assert await probe.session_exists("s1") is True
        assert "s1" not in probe._pool  # did not open a handle or lock

    async def test_session_exists_handles_archive_only_and_cleared_active(self, make_cp, kit):
        cp = make_cp(max_segment_events=2, max_segment_bytes=10**9)
        session = kit.agent_session()
        kit.set_msgs(session, ["m0"])
        await cp.save_agent_step(session, 0, query="q")
        kit.set_msgs(session, ["m0", "m1"])
        await cp.save_agent_step(session, 1, query="q")
        kit.set_msgs(session, ["m0", "m1", "m2"])
        await cp.save_agent_step(session, 2, query="q")
        await cp.close()

        paths = resolve_session_files(cp.options.root, "s1")
        assert len(paths.list_archives()) == 1

        # Active deleted -> probe falls back to archive and sees live entity.
        saved_active = paths.active.read_bytes()
        paths.active.unlink()
        probe = make_cp()
        assert await probe.session_exists("s1") is True

        # Restore active, then clear the only entity -> active has frames with 0 live entities -> False.
        paths.active.write_bytes(saved_active)
        cp2 = make_cp()
        await cp2.release("s1", "agent-1")
        await cp2.close()
        assert await probe.session_exists("s1") is False

    async def test_release_session_deletes_all_files_and_archives(self, make_cp, kit):
        cp = make_cp(max_segment_events=2, max_segment_bytes=10**9)
        session = kit.agent_session()
        kit.set_msgs(session, ["m0"])
        await cp.save_agent_step(session, 0, query="q")
        kit.set_msgs(session, ["m0", "m1"])
        await cp.save_agent_step(session, 1, query="q")
        kit.set_msgs(session, ["m0", "m1", "m2"])
        await cp.save_agent_step(session, 2, query="q")

        paths = resolve_session_files(cp.options.root, "s1")
        paths.snapshot_tmp.write_bytes(b"leftover")
        assert paths.active.exists() and paths.list_archives() and paths.lock.exists()

        await cp.release("s1")
        assert await cp.session_exists("s1") is False
        assert not paths.active.exists()
        assert paths.list_archives() == []
        assert not paths.snapshot_tmp.exists()
        assert not paths.lock.exists()

    async def test_release_session_raises_lock_conflict_when_held_by_other_instance(self, make_cp, kit):
        holder = make_cp()
        session = kit.agent_session()
        kit.set_msgs(session, ["x"])
        await holder.post_agent_execute(session)

        other = make_cp()
        with pytest.raises(SessionLockConflictError):
            await other.release("s1")

    async def test_begin_agent_steps_before_load_still_marks_active(self, make_cp, kit):
        cp = make_cp()
        writer = kit.agent_session()
        # No pre_agent_execute beforehand (same pattern as PersistenceCheckpointer tests).
        assert cp.begin_agent_steps(writer) is None
        kit.set_msgs(writer, ["q", "a1"])
        await cp.save_agent_step(writer, 0, query="q")

        # Concurrent post_agent_execute must observe status=="active" and skip writing.
        temp = kit.agent_session()
        kit.set_msgs(temp, ["q", "a1", "temp"])
        await cp.post_agent_execute(temp)
        assert [f.op for f in _read_frames(cp.options.root / "s1.jsonl")] == ["step"]

        await cp.end_agent_steps(writer, interrupted=False)
        await cp.close()


class TestLruPoolAndLocking:
    async def test_lru_capacity_eviction_keeps_files_and_reloads_seamlessly(self, make_cp, kit):
        cp = make_cp(max_open_handles=2, idle_timeout_seconds=None)
        for sid in ("s1", "s2", "s3"):
            session = kit.agent_session(sid=sid)
            kit.set_msgs(session, [f"msg-{sid}"])
            await cp.post_agent_execute(session)

        assert len(cp._pool) == 2
        assert "s1" not in cp._pool
        assert (cp.options.root / "s1.jsonl").exists()  # evicted handle never deletes files

        # Re-accessing evicted s1 transparently reloads from disk.
        reader = kit.agent_session(sid="s1")
        await cp.pre_agent_execute(reader, None)
        assert kit.contents(reader) == ["msg-s1"]

    async def test_lru_idle_timeout_eviction(self, tmp_path, kit):
        clock = _FakeClock(now=100.0)
        opts = JsonlCheckpointerOptions.from_conf(
            {"root": str(tmp_path / "cp"), "fsync": False, "max_open_handles": 10, "idle_timeout_seconds": 50.0}
        )
        cp = JsonlCheckpointer(opts, monotonic=clock)
        try:
            s1 = kit.agent_session(sid="s1")
            kit.set_msgs(s1, ["one"])
            await cp.post_agent_execute(s1)

            clock.now = 160.0  # > 50s idle for s1
            s2 = kit.agent_session(sid="s2")
            kit.set_msgs(s2, ["two"])
            await cp.post_agent_execute(s2)

            assert "s1" not in cp._pool
            assert "s2" in cp._pool
            assert await cp.session_exists("s1") is True
        finally:
            await cp.close()

    async def test_pinned_active_handle_is_not_evicted(self, make_cp, kit):
        cp = make_cp(max_open_handles=1, idle_timeout_seconds=None)
        s1 = kit.agent_session(sid="s1")
        await cp.pre_agent_execute(s1, None)
        cp.begin_agent_steps(s1)
        kit.set_msgs(s1, ["in-progress"])
        await cp.save_agent_step(s1, 0, query="q")

        s2 = kit.agent_session(sid="s2")
        kit.set_msgs(s2, ["done"])
        await cp.post_agent_execute(s2)

        assert "s1" in cp._pool  # pinned because status == "active"

    async def test_lock_conflict_and_critical_errors_propagate_out_of_post_agent_execute(
        self, make_cp, kit, monkeypatch
    ):
        cp1 = make_cp()
        s1 = kit.agent_session()
        kit.set_msgs(s1, ["a"])
        await cp1.post_agent_execute(s1)

        cp2 = make_cp()
        with pytest.raises(SessionLockConflictError):
            await cp2.post_agent_execute(kit.agent_session())

        with pytest.raises(ValueError):
            await cp1.post_agent_execute(kit.agent_session(sid="../bad"))

        # SnapshotRequiredError must not be swallowed.
        async def raise_snapshot_required(self, *args, **kwargs):
            raise SnapshotRequiredError("need snapshot")

        monkeypatch.setattr(SingleSessionJsonlEngine, "append", raise_snapshot_required)
        kit.set_msgs(s1, ["a", "b"])
        with pytest.raises(SnapshotRequiredError):
            await cp1.post_agent_execute(s1)

        # SessionEngineBrokenError must propagate AND retire the broken handle from the pool.
        async def raise_broken(self, *args, **kwargs):
            raise SessionEngineBrokenError("broken")

        monkeypatch.setattr(SingleSessionJsonlEngine, "append", raise_broken)
        with pytest.raises(SessionEngineBrokenError):
            await cp1.post_agent_execute(s1)
        assert "s1" not in cp1._pool

        # After retiring the broken handle, restoring normal append lets the session recover cleanly.
        monkeypatch.undo()
        kit.set_msgs(s1, ["a", "recovered"])
        await cp1.post_agent_execute(s1)
        assert "s1" in cp1._pool

    async def test_concurrent_evict_preserves_recreated_handle_and_closes_stale_once(
        self, make_cp, kit, monkeypatch
    ):
        cp = make_cp(max_open_handles=10, idle_timeout_seconds=None)
        for sid in ("s1", "s2"):
            sess = kit.agent_session(sid=sid)
            kit.set_msgs(sess, [f"init-{sid}"])
            await cp.post_agent_execute(sess)

        # Keep s3 pinned so the pool stays over capacity after s2 is recreated.
        s3 = kit.agent_session(sid="s3")
        await cp.pre_agent_execute(s3, None)
        cp.begin_agent_steps(s3)
        kit.set_msgs(s3, ["s3-active"])
        await cp.save_agent_step(s3, 0, query="q")

        h_s2_old = cp._pool["s2"]
        cp._options = JsonlCheckpointerOptions(
            root=cp.options.root,
            max_open_handles=1,
            idle_timeout_seconds=None,
            fsync=False,
        )

        s1_closing_entered = asyncio.Event()
        allow_s1_close = asyncio.Event()
        closed_handles = []
        orig_close_evicted = cp._close_evicted

        async def wrapped_close_evicted(handle):
            if handle.session_id == "s1":
                s1_closing_entered.set()
                await allow_s1_close.wait()
            await orig_close_evicted(handle)
            closed_handles.append(handle)

        monkeypatch.setattr(cp, "_close_evicted", wrapped_close_evicted)

        # E1 snapshots [s1, s2(h_s2_old), s3] and suspends while closing s1.
        evict1 = asyncio.create_task(cp._evict())
        await s1_closing_entered.wait()

        # E2 runs concurrently, evicts and closes h_s2_old, and skips pinned s3.
        await cp._evict()
        assert "s2" not in cp._pool
        assert h_s2_old.retired is True
        assert closed_handles.count(h_s2_old) == 1

        # Reopen s2 inside E1's close window so a fresh handle replaces key "s2" in the pool.
        s2_reopened = kit.agent_session(sid="s2")
        await cp.pre_agent_execute(s2_reopened, None)
        cp.begin_agent_steps(s2_reopened)
        kit.set_msgs(s2_reopened, ["init-s2", "reopened-step-0"])
        await cp.save_agent_step(s2_reopened, 0, query="q2")
        h_s2_new = cp._pool["s2"]
        assert h_s2_new is not h_s2_old
        assert len(cp._pool) == 2  # [s3(pinned), s2(h_s2_new, pinned)] -> still over capacity

        # Resume E1: its stale snapshot entry for s2 must be skipped without touching h_s2_new.
        allow_s1_close.set()
        await evict1

        assert cp._pool.get("s2") is h_s2_new
        assert h_s2_new.retired is False
        assert closed_handles.count(h_s2_old) == 1
        assert h_s2_new not in closed_handles

        # Subsequent writes on s2 must succeed without SessionLockConflictError.
        kit.set_msgs(s2_reopened, ["init-s2", "reopened-step-0", "after-evict"])
        await cp.save_agent_step(s2_reopened, 1, query="q2", final=True)
        await cp.end_agent_steps(s2_reopened, interrupted=False)
        await cp.end_agent_steps(s3, interrupted=False)
        await cp.close()

        verify = make_cp()
        reader = kit.agent_session(sid="s2")
        await verify.pre_agent_execute(reader, None)
        assert kit.contents(reader) == ["init-s2", "reopened-step-0", "after-evict"]

    async def test_concurrent_evict_skips_already_removed_key_and_continues_evicting(
        self, make_cp, kit, monkeypatch
    ):
        cp = make_cp(max_open_handles=10, idle_timeout_seconds=None)
        for sid in ("s1", "s2", "s3", "s4"):
            sess = kit.agent_session(sid=sid)
            kit.set_msgs(sess, [f"msg-{sid}"])
            await cp.post_agent_execute(sess)

        cp._options = JsonlCheckpointerOptions(
            root=cp.options.root,
            max_open_handles=1,
            idle_timeout_seconds=None,
            fsync=False,
        )

        s1_closing_entered = asyncio.Event()
        allow_s1_close = asyncio.Event()
        orig_close_evicted = cp._close_evicted

        async def wrapped_close_evicted(handle):
            if handle.session_id == "s1":
                s1_closing_entered.set()
                await allow_s1_close.wait()
            await orig_close_evicted(handle)

        monkeypatch.setattr(cp, "_close_evicted", wrapped_close_evicted)

        # E1 snapshots [s1, s2, s3, s4] and suspends while closing s1.
        evict1 = asyncio.create_task(cp._evict())
        await s1_closing_entered.wait()

        # Hold s3 and s4 busy so E2 evicts only s2 (without recreating it).
        h_s3 = cp._pool["s3"]
        h_s4 = cp._pool["s4"]
        h_s3.users += 1
        h_s4.users += 1
        try:
            await cp._evict()
            assert "s2" not in cp._pool
            assert list(cp._pool.keys()) == ["s3", "s4"]
        finally:
            h_s3.users -= 1
            h_s4.users -= 1

        # Resume E1: it must skip already-removed s2 without KeyError and continue evicting s3.
        allow_s1_close.set()
        await evict1

        assert list(cp._pool.keys()) == ["s4"]


class TestE2eAndPerfCompatibility:
    async def test_perf_wrapper_can_patch_public_coroutines(self, make_cp, kit):
        cp = make_cp()
        called = []
        orig_post = cp.post_agent_execute

        async def wrapped_post(session):
            called.append(session.session_id())
            return await orig_post(session)

        cp.post_agent_execute = wrapped_post
        session = kit.agent_session()
        kit.set_msgs(session, ["perf"])
        await cp.post_agent_execute(session)
        assert called == ["s1"]
        assert await cp.session_exists("s1") is True

    async def test_killed_process_resumes_from_last_completed_step_e2e(
        self, tmp_path, monkeypatch, restore_default_checkpointer
    ):
        class _ProcessKilled(BaseException):
            pass

        query = "先算1+2再算3+4"
        root = tmp_path / "e2e_cp"

        cp_a = await CheckpointerFactory.create(
            CheckpointerConfig(type="jsonl", conf={"root": str(root), "fsync": False})
        )
        CheckpointerFactory.set_default_checkpointer(cp_a)
        agent_a = make_step_agent("e2e-agent")
        session_a = create_agent_session(session_id="crash-1", card=agent_a.card)
        await session_a.pre_run(inputs=None)

        llm_a = MockLLMModel()
        llm_a.set_responses(
            [
                create_tool_call_response("add", '{"a": 1, "b": 2}'),
                create_tool_call_response("add", '{"a": 3, "b": 4}'),
            ]
        )
        monkeypatch.setattr(agent_a, "_get_llm", lambda: llm_a)

        executions = {"count": 0}
        original_execute = agent_a._execute_tool_call

        async def dying_execute(ctx, tool_calls, session, context):
            executions["count"] += 1
            if executions["count"] >= 2:
                raise _ProcessKilled()
            return await original_execute(ctx, tool_calls, session, context)

        monkeypatch.setattr(agent_a, "_execute_tool_call", dying_execute)
        cp_a.end_agent_steps = AsyncMock()

        with pytest.raises(_ProcessKilled):
            await agent_a.invoke({"query": query}, session=session_a)

        await cp_a.close()
        assert [f.op for f in _read_frames(root / "crash-1.jsonl")] == ["step"]

        # Process B: restarts against the same jsonl directory.
        cp_b = await CheckpointerFactory.create(
            CheckpointerConfig(type="jsonl", conf={"root": str(root), "fsync": False})
        )
        try:
            CheckpointerFactory.set_default_checkpointer(cp_b)
            agent_b = make_step_agent("e2e-agent")
            session_b = create_agent_session(session_id="crash-1", card=agent_b.card)
            await session_b.pre_run(inputs=None)

            assert session_b.peek_agent_step_resume() == StepResume(iteration=0, query=query)

            llm_b = MockLLMModel()
            llm_b.set_responses(
                [
                    create_tool_call_response("add", '{"a": 3, "b": 4}'),
                    create_text_response("3 和 7"),
                ]
            )
            monkeypatch.setattr(agent_b, "_get_llm", lambda: llm_b)

            result = await agent_b.invoke({"query": query}, session=session_b)
            assert result["result_type"] == "answer"
            await session_b.commit()

            # Append-only guarantee: prior step record is preserved, no redundant full upsert written.
            ops_after = [f.op for f in _read_frames(root / "crash-1.jsonl")]
            assert ops_after[0] == "step"
            assert "upsert" not in ops_after
        finally:
            await cp_b.close()


class TestOffloadEncodeAndThresholdLifecycle:
    async def test_8mib_to_1mib_downgrade_rotates_before_next_checkpointer_write(self, make_cp, kit):
        cp8 = make_cp(max_segment_bytes=8 * 1024 * 1024, max_segment_events=1000)
        s = kit.agent_session()
        await cp8.pre_agent_execute(s, None)
        kit.set_msgs(s, ["x" * (1024 * 1024 + 256)])
        await cp8.save_agent_step(s, 0, query="q")
        await cp8.close()

        cp1 = make_cp(max_segment_bytes=1024 * 1024, max_segment_events=1000)
        s2 = kit.agent_session()
        await cp1.pre_agent_execute(s2, None)
        kit.set_msgs(s2, ["x" * (1024 * 1024 + 256), "next"])
        await cp1.save_agent_step(s2, 1, query="q")
        paths = resolve_session_files(cp1.options.root, "s1")
        assert len(paths.list_archives()) == 1
        assert _read_frames(paths.active)[0].op == "snapshot"
        await cp1.close()

    async def test_checkpointer_offloads_codec_for_all_domains_and_archive_fallback(self, make_cp, kit, monkeypatch):
        loop_tid = threading.get_ident()
        encode_tids: list[int] = []
        diff_tids: list[int] = []
        json_safe_tids: list[int] = []
        real_encode = engine_module.encode_line
        real_diff = JsonlCheckpointer._diff_agent
        real_json_safe = checkpointer_module.to_json_safe

        def spy_encode(*args, **kwargs):
            encode_tids.append(threading.get_ident())
            return real_encode(*args, **kwargs)

        def spy_diff(session, entity):
            diff_tids.append(threading.get_ident())
            return real_diff(session, entity)

        def spy_json_safe(obj):
            json_safe_tids.append(threading.get_ident())
            return real_json_safe(obj)

        monkeypatch.setattr(engine_module, "encode_line", spy_encode)
        monkeypatch.setattr(JsonlCheckpointer, "_diff_agent", staticmethod(spy_diff))
        monkeypatch.setattr(checkpointer_module, "to_json_safe", spy_json_safe)

        cp = make_cp(max_segment_events=4, max_segment_bytes=10**9)
        agent_s = kit.agent_session()
        await cp.pre_agent_execute(agent_s, None)
        kit.set_msgs(agent_s, ["m0"])
        await cp.save_agent_step(agent_s, 0, query="q")

        team_s = kit.agent_session(team_id="team-1")
        team_s.state().update_global({"team_k": "v1"})
        await cp.post_agent_team_execute(team_s)

        wf_s = _wf_session()
        wf_s.state().update_and_commit_workflow_state({"wf_k": "v1"})
        await cp.graph_store().save("s1", wf_s.workflow_id(), _graph_state())
        await cp.post_workflow_execute(wf_s, {TASK_STATUS_INTERRUPT: {"id": "n1"}}, None)

        # Release agent entity writes OP_CLEAR through worker too.
        await cp.release("s1", agent_id="agent-1")
        paths = resolve_session_files(cp.options.root, "s1")
        assert len(paths.list_archives()) >= 1
        assert any(f.op == "clear" and f.ns == "agent" for f in _read_frames(paths.active))
        await cp.close()

        # Simulate archive fallback: deleting active forces rotate_with_snapshot on recovery.
        paths.active.unlink()
        encode_tids_before_fallback = len(encode_tids)
        cp2 = make_cp(max_segment_events=100, max_segment_bytes=10**9)
        wf_r = _wf_session()
        ui = InteractiveInput()
        ui.update("n1", {"ok": True})
        await cp2.pre_workflow_execute(wf_r, ui)
        assert wf_r.state().get_state()["workflow_state"]["wf_k"] == "v1"
        assert len(encode_tids) > encode_tids_before_fallback
        assert all(tid != loop_tid for tid in encode_tids)
        assert diff_tids and all(tid == loop_tid for tid in diff_tids)
        assert json_safe_tids and all(tid == loop_tid for tid in json_safe_tids)
        await cp2.close()

    async def test_hot_rotate_plus_append_uses_exactly_two_executor_dispatches(self, make_cp, kit, monkeypatch):
        cp = make_cp(max_segment_events=1, max_segment_bytes=10**9)
        s = kit.agent_session()
        await cp.pre_agent_execute(s, None)
        kit.set_msgs(s, ["m0"])
        await cp.save_agent_step(s, 0, query="q")

        loop = asyncio.get_running_loop()
        dispatches = {"n": 0}
        real_run_in_executor = loop.run_in_executor

        def counted(*args, **kwargs):
            dispatches["n"] += 1
            return real_run_in_executor(*args, **kwargs)

        monkeypatch.setattr(loop, "run_in_executor", counted)
        kit.set_msgs(s, ["m0", "m1"])
        await cp.save_agent_step(s, 1, query="q")
        # 1 dispatch for rotate_with_snapshot + 1 dispatch for append.
        assert dispatches["n"] == 2

    async def test_mutating_live_session_while_worker_encodes_does_not_corrupt_persisted_frame(
        self, make_cp, kit, monkeypatch
    ):
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()
        real_encode = engine_module.encode_line

        def blocking_encode(env):
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            return real_encode(env)

        monkeypatch.setattr(engine_module, "encode_line", blocking_encode)
        cp = make_cp()
        s = kit.agent_session()
        await cp.pre_agent_execute(s, None)
        kit.set_msgs(s, ["captured"])
        s.state().update_global({"nested": ["initial"]})

        task = asyncio.create_task(cp.save_agent_step(s, 0, query="q"))
        await asyncio.wait_for(entered.wait(), 5)
        # Mutate live session state directly (not a deepcopy) while worker encodes the captured payload.
        kit.set_msgs(s, ["captured", "mutated_later"])
        live = s.state().get_state(copied=False)
        live["global_state"]["nested"].append("mutated_later")
        assert s.state().get_global("nested") == ["initial", "mutated_later"]
        release.set()
        await task
        await cp.close()

        restarted = make_cp()
        reader = kit.agent_session()
        await restarted.pre_agent_execute(reader, None)
        assert kit.contents(reader) == ["captured"]
        assert reader.state().get_global("nested") == ["initial"]

    @pytest.mark.parametrize("cancel_count", [1, 2])
    async def test_single_and_double_cancel_during_worker_encode_never_release_lock_early(
        self, make_cp, kit, monkeypatch, cancel_count
    ):
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()
        real_encode = engine_module.encode_line

        def blocking_encode(env):
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            return real_encode(env)

        cp = make_cp()
        s = kit.agent_session()
        await cp.pre_agent_execute(s, None)
        kit.set_msgs(s, ["m0"])
        await cp.save_agent_step(s, 0, query="q")

        monkeypatch.setattr(engine_module, "encode_line", blocking_encode)
        kit.set_msgs(s, ["m0", "m1"])
        save_task = asyncio.create_task(cp.save_agent_step(s, 1, query="q"))
        await asyncio.wait_for(entered.wait(), 5)

        # Deliver cancel(s), yielding between them so a second cancel hits the active wait loop.
        for _ in range(cancel_count):
            save_task.cancel()
            await asyncio.sleep(0)

        # Both a concurrent reader and a concurrent writer going through _session() must stay blocked
        # until the in-flight commit finishes and advances baseline.
        reader = kit.agent_session()
        reader_task = asyncio.create_task(cp.pre_agent_execute(reader, None))
        writer = kit.agent_session()
        kit.set_msgs(writer, ["m0", "m1", "m2"])
        writer_task = asyncio.create_task(cp.save_agent_step(writer, 2, query="q"))
        await asyncio.sleep(0)
        assert not save_task.done()
        assert not reader_task.done()
        assert not writer_task.done()

        monkeypatch.setattr(engine_module, "encode_line", real_encode)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await save_task
        await reader_task
        await writer_task
        assert kit.contents(reader) == ["m0", "m1"]

        await cp.close()
        restarted = make_cp()
        final_reader = kit.agent_session()
        await restarted.pre_agent_execute(final_reader, None)
        assert kit.contents(final_reader) == ["m0", "m1", "m2"]
        await restarted.close()

    async def test_concurrent_close_waits_for_inflight_worker_encode(self, make_cp, kit, monkeypatch):
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()
        real_encode = engine_module.encode_line

        def blocking_encode(env):
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            return real_encode(env)

        cp = make_cp(max_open_handles=2, idle_timeout_seconds=None)
        s = kit.agent_session()
        await cp.pre_agent_execute(s, None)
        monkeypatch.setattr(engine_module, "encode_line", blocking_encode)
        kit.set_msgs(s, ["m0"])

        save_task = asyncio.create_task(cp.save_agent_step(s, 0, query="q"))
        await asyncio.wait_for(entered.wait(), 5)

        close_task = asyncio.create_task(cp.close())
        await asyncio.sleep(0)
        assert not close_task.done()

        release.set()
        await save_task
        await close_task
        assert "s1" not in cp._pool

        restarted = make_cp()
        reader = kit.agent_session()
        await restarted.pre_agent_execute(reader, None)
        assert kit.contents(reader) == ["m0"]
        await restarted.close()

    async def test_concurrent_release_waits_for_inflight_worker_encode(self, make_cp, kit, monkeypatch):
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()
        real_encode = engine_module.encode_line

        def blocking_encode(env):
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            return real_encode(env)

        cp = make_cp()
        s = kit.agent_session()
        await cp.pre_agent_execute(s, None)
        kit.set_msgs(s, ["m0"])
        await cp.save_agent_step(s, 0, query="q")
        paths = resolve_session_files(cp.options.root, "s1")

        monkeypatch.setattr(engine_module, "encode_line", blocking_encode)
        kit.set_msgs(s, ["m0", "m1"])
        save_task = asyncio.create_task(cp.save_agent_step(s, 1, query="q"))
        await asyncio.wait_for(entered.wait(), 5)

        release_task = asyncio.create_task(cp.release("s1"))
        await asyncio.sleep(0)
        assert not release_task.done()
        assert paths.active.exists()
        assert cp._pool["s1"].engine.is_open

        release.set()
        await save_task
        await release_task
        assert "s1" not in cp._pool
        assert not paths.active.exists()

    async def test_over_capacity_evict_skips_inflight_worker_encode_handle(self, make_cp, kit, monkeypatch):
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()
        real_encode = engine_module.encode_line

        def blocking_encode(env):
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            return real_encode(env)

        cp = make_cp(max_open_handles=1, idle_timeout_seconds=None)
        s1 = kit.agent_session(sid="s1")
        await cp.pre_agent_execute(s1, None)
        inflight_handle = cp._pool["s1"]

        monkeypatch.setattr(engine_module, "encode_line", blocking_encode)
        kit.set_msgs(s1, ["m0"])
        save_task = asyncio.create_task(cp.save_agent_step(s1, 0, query="q"))
        await asyncio.wait_for(entered.wait(), 5)

        # Open a second session so len(_pool) == 2 > max_open_handles == 1 and _evict() runs.
        monkeypatch.setattr(engine_module, "encode_line", real_encode)
        s2 = kit.agent_session(sid="s2")
        await cp.pre_agent_execute(s2, None)
        await cp._evict()

        # The in-flight s1 handle must remain open and identical in the pool.
        assert cp._pool.get("s1") is inflight_handle
        assert inflight_handle.engine.is_open

        release.set()
        await save_task
        await cp.close()

    async def test_workflow_multi_node_update_dict_insertion_order_preserved_with_offload(self, make_cp):
        cp = make_cp()
        wf = _wf_session()
        # z_node updates before a_node; alphabetical reordering would corrupt final winner on commit.
        NodeSession(wf, "z_node").state().update_global({"winner": "first"})
        NodeSession(wf, "a_node").state().update_global({"winner": "last"})
        await cp.graph_store().save("s1", wf.workflow_id(), _graph_state())
        await cp.post_workflow_execute(wf, {TASK_STATUS_INTERRUPT: {"id": "n1"}}, None)
        await cp.close()

        restarted = make_cp()
        resumed = _wf_session()
        ui = InteractiveInput()
        ui.update("n1", {"go": True})
        await restarted.pre_workflow_execute(resumed, ui)
        resumed.state().commit()
        assert resumed.state().get_global("winner") == "last"
        await restarted.close()
