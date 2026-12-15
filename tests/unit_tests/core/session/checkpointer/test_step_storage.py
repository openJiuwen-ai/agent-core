# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from unittest.mock import Mock

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from openjiuwen.core.foundation.llm.schema.message import UserMessage
from openjiuwen.core.foundation.store import DbBasedKVStore
from openjiuwen.core.graph.store import create_serializer
from openjiuwen.core.session.checkpointer.step_storage import (
    SESSION_NAMESPACE_AGENT_STEP,
    AgentStepStorage,
    StepResume,
)
from openjiuwen.core.session.config.base import Config
from openjiuwen.core.session.internal.agent import AgentSession
from tests.unit_tests.core.session.checkpointer.test_persistence_storage import MockKVStore

_SERDE = create_serializer("pickle")


def make_session(sid: str, aid: str) -> AgentSession:
    session = AgentSession(session_id=sid, config=Config())
    session.agent_id = Mock(return_value=aid)
    return session


def set_msgs(session: AgentSession, texts: list[str]) -> None:
    session.state().update_global({
        "context": {
            "cid": {
                "messages": [UserMessage(content=t) for t in texts],
                "offload_messages": {},
            }
        }
    })


def contents(session: AgentSession) -> list[str]:
    state = session.state().get_global("context") or {}
    return [m.content for m in (state.get("cid") or {}).get("messages", [])]


def prefix(sid: str = "s1", aid: str = "agent-1") -> str:
    return f"{sid}:{SESSION_NAMESPACE_AGENT_STEP}:{aid}:"


def keys(kv: MockKVStore, sid: str = "s1", aid: str = "agent-1") -> list[str]:
    p = prefix(sid, aid)
    return sorted(k for k in kv._store if k.startswith(p))


def load(kv: MockKVStore, key: str):
    return _SERDE.loads_typed(("pickle", kv._store[key]))


class _FlakyKVStore(MockKVStore):
    """MockKVStore whose first ``set`` fails, mimicking a full disk."""

    def __init__(self):
        super().__init__()
        self.fail_next = True

    async def set(self, key: str, value):
        if self.fail_next:
            self.fail_next = False
            raise OSError("disk full")
        await super().set(key, value)


@pytest.mark.asyncio
async def test_full_state_fallback_logs_once_per_track(monkeypatch):
    """Dotted state keys silently disable deltas; surface that once."""
    import openjiuwen.core.session.checkpointer.step_storage as step_storage_module
    from openjiuwen.core.session.state.base import AGENT_STATE_KEY

    kv = MockKVStore()
    storage = AgentStepStorage(kv)
    session = make_session("s-full", "agent-1")
    set_msgs(session, ["q"])
    state = session.state().get_state()
    state[AGENT_STATE_KEY]["dotted.key"] = "value"
    session.state().set_state(state)

    warnings = []
    monkeypatch.setattr(
        step_storage_module.session_logger,
        "warning",
        lambda *args, **kwargs: warnings.append((args, kwargs)),
    )

    await storage.append(session, kind="step", iteration=0, query="q")
    await storage.append(session, kind="step", iteration=1, query="q")

    reasons = [kwargs.get("metadata", {}).get("reason") for _, kwargs in warnings]
    assert reasons.count("state_full_fallback") == 1
    assert load(kv, keys(kv, "s-full", "agent-1")[-1]).state_full is not None


@pytest.mark.asyncio
async def test_first_append_is_reset_then_append():
    kv = MockKVStore()
    storage = AgentStepStorage(kv)
    session = make_session("s1", "agent-1")

    set_msgs(session, ["q", "a1"])
    await storage.append(session, kind="step", iteration=0, query="q")
    set_msgs(session, ["q", "a1", "a2"])
    await storage.append(session, kind="step", iteration=1, query="q")

    ks = keys(kv)
    assert ks == [prefix() + "0" * 20, prefix() + "0" * 19 + "1"]
    assert [d.kind for d in load(kv, ks[0]).context] == ["reset"]
    assert [d.kind for d in load(kv, ks[1]).context] == ["append"]


@pytest.mark.asyncio
async def test_failed_write_keeps_baseline_and_next_record_covers_both_rounds():
    kv = _FlakyKVStore()
    storage = AgentStepStorage(kv)
    session = make_session("s1", "agent-1")

    set_msgs(session, ["q", "a1"])
    with pytest.raises(OSError):
        await storage.append(session, kind="step", iteration=0, query="q")

    set_msgs(session, ["q", "a1", "a2"])
    await storage.append(session, kind="step", iteration=1, query="q")

    ks = keys(kv)
    assert ks == [prefix() + "0" * 20]
    record = load(kv, ks[0])
    assert [d.kind for d in record.context] == ["reset"]
    messages = record.context[0].messages
    assert [m["content"] for m in messages] == ["q", "a1", "a2"]
    assert record.iteration == 1


@pytest.mark.asyncio
async def test_forget_session_drops_memory_track_but_keeps_kv_for_recover():
    kv = MockKVStore()
    storage = AgentStepStorage(kv)
    session = make_session("s1", "agent-1")
    set_msgs(session, ["q", "a1"])
    await storage.append(session, kind="step", iteration=0, query="q")
    assert storage.has_records(session) is True
    before = list(keys(kv, "s1"))

    storage.forget_session("s1")

    assert storage.has_records(session) is False
    assert keys(kv, "s1") == before

    rebuilt = make_session("s1", "agent-1")
    await storage.recover(rebuilt)
    assert contents(rebuilt) == ["q", "a1"]
    assert storage.has_records(rebuilt) is True


@pytest.mark.asyncio
async def test_forget_session_force_false_keeps_busy_tracks_only():
    kv = MockKVStore()
    storage = AgentStepStorage(kv)

    idle = make_session("s-idle", "agent-1")
    set_msgs(idle, ["q"])
    await storage.append(idle, kind="step", iteration=0, query="q")
    await storage.end(idle, interrupted=False)
    assert storage.status(idle) == "idle"

    active = make_session("s-active", "agent-1")
    storage.begin(active)
    set_msgs(active, ["q"])
    await storage.append(active, kind="step", iteration=0, query="q")
    assert storage.status(active) == "active"

    interrupted = make_session("s-int", "agent-1")
    set_msgs(interrupted, ["q"])
    await storage.end(interrupted, interrupted=True)
    assert storage.status(interrupted) == "interrupted"

    pending = make_session("s-pend", "agent-1")
    set_msgs(pending, ["q"])
    await storage.append(pending, kind="step", iteration=0, query="q")
    # Recover into a fresh storage view so status becomes resume_pending.
    pending_store = AgentStepStorage(kv)
    pending_reader = make_session("s-pend", "agent-1")
    await pending_store.recover(pending_reader)
    assert pending_store.status(pending_reader) == "resume_pending"

    storage.forget_session("s-idle", force=False)
    storage.forget_session("s-active", force=False)
    storage.forget_session("s-int", force=False)
    pending_store.forget_session("s-pend", force=False)

    assert storage.has_records(idle) is False
    assert storage.has_records(active) is True
    assert storage.status(active) == "active"
    assert storage.has_records(interrupted) is True
    assert storage.status(interrupted) == "interrupted"
    assert pending_store.has_records(pending_reader) is True
    assert pending_store.status(pending_reader) == "resume_pending"

    # force=True (release path) still drops busy tracks after keys are gone.
    storage.forget_session("s-active", force=True)
    assert storage.has_records(active) is False


@pytest.mark.asyncio
async def test_lru_evicts_coldest_idle_track_and_keeps_kv():
    kv = MockKVStore()
    storage = AgentStepStorage(kv, track_max=2)

    s1 = make_session("s1", "agent-1")
    s2 = make_session("s2", "agent-1")
    s3 = make_session("s3", "agent-1")
    for session, text in ((s1, "a"), (s2, "b"), (s3, "c")):
        set_msgs(session, [text])
        await storage.append(session, kind="step", iteration=0, query=text)
        await storage.end(session, interrupted=False)

    assert len(storage._tracks) == 2
    assert storage.has_records(s1) is False  # coldest idle evicted
    assert storage.has_records(s2) is True
    assert storage.has_records(s3) is True
    assert keys(kv, "s1")  # durable keys remain

    rebuilt = make_session("s1", "agent-1")
    await storage.recover(rebuilt)
    assert contents(rebuilt) == ["a"]
    assert storage.has_records(rebuilt) is True
    # recover makes s1 hot; overflow drops another cold idle (s2).
    assert len(storage._tracks) == 2
    assert storage.has_records(s2) is False


@pytest.mark.asyncio
async def test_lru_does_not_evict_busy_tracks_when_over_capacity():
    kv = MockKVStore()
    storage = AgentStepStorage(kv, track_max=1)

    busy = make_session("busy", "agent-1")
    storage.begin(busy)
    set_msgs(busy, ["q"])
    await storage.append(busy, kind="step", iteration=0, query="q")
    assert storage.status(busy) == "active"

    for i in range(3):
        idle = make_session(f"idle-{i}", "agent-1")
        set_msgs(idle, [f"z{i}"])
        await storage.append(idle, kind="step", iteration=0, query=f"z{i}")
        await storage.end(idle, interrupted=False)

    assert storage.has_records(busy) is True
    assert storage.status(busy) == "active"
    assert list(storage._tracks) == [("busy", "agent-1")]


@pytest.mark.asyncio
async def test_lru_disabled_when_track_max_none():
    kv = MockKVStore()
    storage = AgentStepStorage(kv, track_max=None)
    for i in range(5):
        session = make_session(f"s{i}", "agent-1")
        set_msgs(session, [str(i)])
        await storage.append(session, kind="step", iteration=0, query=str(i))
        await storage.end(session, interrupted=False)
    assert len(storage._tracks) == 5


@pytest.mark.asyncio
async def test_recover_in_fresh_process_replays_and_continues_seq():
    kv = MockKVStore()
    writer = AgentStepStorage(kv)
    session_a = make_session("s1", "agent-1")
    set_msgs(session_a, ["q"])
    await writer.append(session_a, kind="step", iteration=0, query="q")
    set_msgs(session_a, ["q", "a1", "a2"])
    await writer.append(session_a, kind="step", iteration=1, query="q")

    storage_b = AgentStepStorage(kv)
    session_b = make_session("s1", "agent-1")
    await storage_b.recover(session_b)

    assert contents(session_b) == ["q", "a1", "a2"]
    assert storage_b.status(session_b) == "resume_pending"
    assert storage_b.peek_resume(session_b) == StepResume(iteration=1, query="q")
    assert storage_b.begin(session_b) == StepResume(1, "q")
    assert storage_b.peek_resume(session_b) is None

    set_msgs(session_b, ["q", "a1", "a2", "a3"])
    await storage_b.append(session_b, kind="step", iteration=2, query="q")
    assert keys(kv)[-1] == prefix() + "0" * 19 + "2"


@pytest.mark.asyncio
async def test_recover_truncates_from_first_corrupt_record():
    kv = MockKVStore()
    writer = AgentStepStorage(kv)
    session_a = make_session("s1", "agent-1")
    for i, texts in enumerate([["q"], ["q", "a1"], ["q", "a1", "a2"]]):
        set_msgs(session_a, texts)
        await writer.append(session_a, kind="step", iteration=i, query="q")

    ks = keys(kv)
    assert len(ks) == 3
    kv._store[ks[1]] = b"garbage"

    storage_b = AgentStepStorage(kv)
    session_b = make_session("s1", "agent-1")
    await storage_b.recover(session_b)

    assert contents(session_b) == ["q"]
    assert keys(kv) == [prefix() + "0" * 20]
    await storage_b.append(session_b, kind="step", iteration=0, query="q")
    assert keys(kv)[-1] == prefix() + "0" * 19 + "1"


@pytest.mark.asyncio
async def test_like_wildcards_and_agent_prefix_do_not_leak(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'kv.db'}")
    kv = DbBasedKVStore(engine)
    try:
        storage = AgentStepStorage(kv)
        for sid, aid in [("a_b", "agent"), ("axb", "agent"), ("a_b", "agent:x")]:
            session = make_session(sid, aid)
            set_msgs(session, ["q"])
            await storage.append(session, kind="step", iteration=0, query="q")

        await storage.clear("a_b", "agent")

        remaining = await kv.get_by_prefix("a")
        assert sorted(remaining) == [
            "a_b:agent-step:agent:x:" + "0" * 20,
            "axb:agent-step:agent:" + "0" * 20,
        ]

        fresh = AgentStepStorage(kv)
        session = make_session("a_b", "agent")
        await fresh.recover(session)
        assert fresh.status(session) is None
        assert contents(session) == []
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_writer_process_recover_uses_baseline_without_reading():
    kv = MockKVStore()
    storage = AgentStepStorage(kv)
    session = make_session("s1", "agent-1")
    set_msgs(session, ["q", "a1"])
    await storage.append(session, kind="step", iteration=0, query="q")

    reads: list[str] = []
    original = kv.get_by_prefix

    async def spy(p):
        reads.append(p)
        return await original(p)

    kv.get_by_prefix = spy

    temp_session = make_session("s1", "agent-1")
    await storage.recover(temp_session)

    assert contents(temp_session) == ["q", "a1"]
    assert reads == []


@pytest.mark.asyncio
async def test_end_writes_interrupt_even_without_baseline_and_final_only_with_records():
    kv = MockKVStore()
    storage = AgentStepStorage(kv)

    interrupted = make_session("s-int", "agent-1")
    await storage.end(interrupted, interrupted=True)
    assert [load(kv, k).kind for k in keys(kv, "s-int")] == ["interrupt"]
    assert storage.status(interrupted) == "interrupted"

    finished = make_session("s-fin", "agent-1")
    storage.begin(finished)
    set_msgs(finished, ["q"])
    await storage.append(finished, kind="step", iteration=0, query="q")
    await storage.end(finished, interrupted=False)
    assert [load(kv, k).kind for k in keys(kv, "s-fin")] == ["step", "final"]
    assert storage.status(finished) == "idle"
    await storage.end(finished, interrupted=False)
    assert [load(kv, k).kind for k in keys(kv, "s-fin")] == ["step", "final"]

    untouched = make_session("s-idle", "agent-1")
    storage.begin(untouched)
    await storage.end(untouched, interrupted=False)
    assert keys(kv, "s-idle") == []


@pytest.mark.asyncio
async def test_session_without_agent_card_is_ignored():
    """Card-less sessions have no agent id; step storage must not crash on them."""
    kv = MockKVStore()
    storage = AgentStepStorage(kv)
    session = AgentSession(session_id="s-nocard", config=Config())

    assert storage.begin(session) is None
    assert storage.peek_resume(session) is None
    assert storage.has_records(session) is False
    assert storage.status(session) is None
    await storage.append(session, kind="step", iteration=0, query="q")
    await storage.recover(session)
    await storage.end(session, interrupted=False)

    assert kv._store == {}


@pytest.mark.asyncio
async def test_append_does_not_mutate_live_state():
    """The live-state fast path must only read; the window key stays out of it."""
    session = make_session("s1", "agent-1")
    set_msgs(session, ["q", "a1"])
    storage = AgentStepStorage(MockKVStore())

    await storage.append(session, kind="step", iteration=0, query="q")

    live = session.state().get_global(None)
    assert "context" in live
    assert "__step_context_window__" not in live
    assert [m.content for m in live["context"]["cid"]["messages"]] == ["q", "a1"]
