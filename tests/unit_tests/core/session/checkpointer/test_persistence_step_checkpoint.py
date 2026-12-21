# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import text
from sqlalchemy.sql.elements import TextClause

from openjiuwen.core.common.constants.constant import INTERACTIVE_INPUT
from openjiuwen.core.foundation.llm.schema.message import UserMessage
from openjiuwen.core.session.agent import create_agent_session
from openjiuwen.core.session.checkpointer import CheckpointerFactory
from openjiuwen.core.session.checkpointer.inmemory import InMemoryCheckpointer
from openjiuwen.core.session.checkpointer.persistence import (
    PersistenceCheckpointer,
    PersistenceCheckpointerProvider,
    _commit_durability_issue,
)
from openjiuwen.core.session.checkpointer.step_storage import SESSION_NAMESPACE_AGENT_STEP, StepResume
from openjiuwen.core.session.config.base import Config
from openjiuwen.core.session.internal.agent import AgentSession
from openjiuwen.core.session.interaction.interactive_input import InteractiveInput
from openjiuwen.core.single_agent import AgentCard
from tests.unit_tests.core.session.checkpointer.test_persistence_storage import MockKVStore
from tests.unit_tests.core.session.checkpointer.test_step_storage import contents, keys, load, set_msgs


def make_session(sid: str = "s1", aid: str = "agent-1") -> AgentSession:
    session = AgentSession(session_id=sid, config=Config())
    session.agent_id = Mock(return_value=aid)
    return session


@pytest.mark.asyncio
async def test_pre_agent_execute_replays_steps_over_older_blob():
    kv = MockKVStore()
    cp = PersistenceCheckpointer(kv)
    writer = make_session()
    set_msgs(writer, ["q"])
    await cp.post_agent_execute(writer)
    assert await cp._agent_storage.exists(writer) is True

    assert cp.begin_agent_steps(writer) is None
    set_msgs(writer, ["q", "a1"])
    await cp.save_agent_step(writer, 0, query="q")
    set_msgs(writer, ["q", "a1", "a2"])
    await cp.save_agent_step(writer, 1, query="q")

    reader = make_session()
    restarted = PersistenceCheckpointer(kv)
    await restarted.pre_agent_execute(reader, None)

    assert contents(reader) == ["q", "a1", "a2"]
    assert restarted.peek_agent_step_resume(reader) == StepResume(iteration=1, query="q")


@pytest.mark.asyncio
async def test_interrupt_appends_record_and_skips_blob():
    kv = MockKVStore()
    cp = PersistenceCheckpointer(kv)
    session = make_session()
    set_msgs(session, ["q"])

    await cp.interrupt_agent_execute(session)

    assert await cp._agent_storage.exists(session) is False
    assert load(kv, keys(kv)[-1]).kind == "interrupt"

    reader = make_session()
    restarted = PersistenceCheckpointer(kv)
    await restarted.pre_agent_execute(reader, None)
    assert restarted._step_storage.status(reader) == "interrupted"
    assert restarted.peek_agent_step_resume(reader) is None


@pytest.mark.asyncio
async def test_interactive_input_survives_interrupt_save_and_restore():
    """HITL 中断恢复的 InteractiveInput 随 checkpoint 落盘后必须能读回来。"""
    kv = MockKVStore()
    cp = PersistenceCheckpointer(kv)
    session = make_session()

    # pre_agent_execute 把调用方的 InteractiveInput 写进 session state，
    # 中断后的轮次结束提交会把这份 state 连同它一起 pickle 进 blob。
    interactive_input = InteractiveInput(raw_inputs="确认")
    await cp.pre_agent_execute(session, interactive_input)
    assert session.state().get(INTERACTIVE_INPUT) == [interactive_input]

    await cp.post_agent_execute(session)
    assert await cp._agent_storage.exists(session) is True

    reader = make_session()
    restarted = PersistenceCheckpointer(kv)
    await restarted.pre_agent_execute(reader, None)

    assert reader.state().get(INTERACTIVE_INPUT) == [interactive_input]


@pytest.mark.asyncio
async def test_forget_agent_steps_drops_idle_baseline_keeps_kv_and_busy_tracks():
    kv = MockKVStore()
    cp = PersistenceCheckpointer(kv)

    idle = make_session("s-idle", "agent-1")
    cp.begin_agent_steps(idle)
    set_msgs(idle, ["q", "a1"])
    await cp.save_agent_step(idle, 0, query="q")
    await cp.end_agent_steps(idle, interrupted=False)
    assert cp._step_storage.status(idle) == "idle"
    before = list(keys(kv, "s-idle"))

    active = make_session("s-active", "agent-1")
    cp.begin_agent_steps(active)
    set_msgs(active, ["q"])
    await cp.save_agent_step(active, 0, query="q")
    assert cp._step_storage.status(active) == "active"

    cp.forget_agent_steps("s-idle")
    cp.forget_agent_steps("s-active")

    assert cp._step_storage.has_records(idle) is False
    assert keys(kv, "s-idle") == before
    assert cp._step_storage.has_records(active) is True
    assert cp._step_storage.status(active) == "active"

    rebuilt = make_session("s-idle", "agent-1")
    await cp.pre_agent_execute(rebuilt, None)
    assert contents(rebuilt) == ["q", "a1"]
    assert cp._step_storage.has_records(rebuilt) is True


@pytest.mark.asyncio
async def test_settle_agent_steps_lets_switch_off_run_commit_after_a_crash():
    kv = MockKVStore()
    writer = PersistenceCheckpointer(kv)
    session = make_session()
    writer.begin_agent_steps(session)
    set_msgs(session, ["q", "a1"])
    await writer.save_agent_step(session, 0, query="q")
    assert len(keys(kv)) == 1

    # A fresh process replays the crashed run; the switch-off host never begins.
    reader_session = make_session()
    restarted = PersistenceCheckpointer(kv)
    await restarted.pre_agent_execute(reader_session, None)
    assert restarted._step_storage.status(reader_session) == "resume_pending"
    assert restarted.peek_agent_step_resume(reader_session) == StepResume(iteration=0, query="q")

    restarted.settle_agent_steps(reader_session)

    assert restarted._step_storage.status(reader_session) == "idle"
    assert restarted.peek_agent_step_resume(reader_session) is None
    assert len(keys(kv)) == 1  # settling neither appends nor deletes a record

    set_msgs(reader_session, ["q", "a1", "a2"])
    await restarted.post_agent_execute(reader_session)

    assert keys(kv) == []
    assert await restarted._agent_storage.exists(reader_session) is True

    recovered = make_session()
    reloaded = PersistenceCheckpointer(kv)
    await reloaded.pre_agent_execute(recovered, None)
    assert contents(recovered) == ["q", "a1", "a2"]


@pytest.mark.asyncio
async def test_mid_task_commit_keeps_records_and_skips_blob():
    kv = MockKVStore()
    cp = PersistenceCheckpointer(kv)
    writer = make_session()
    set_msgs(writer, ["q"])
    await cp.post_agent_execute(writer)
    _, blob_key = cp._agent_storage._build_state_keys("s1", "agent-1")
    blob_before = kv._store[blob_key]

    cp.begin_agent_steps(writer)
    set_msgs(writer, ["q", "a1"])
    await cp.save_agent_step(writer, 0, query="q")

    temp = make_session()
    await cp.pre_agent_execute(temp, None)
    set_msgs(temp, ["q", "a1", "temporary"])
    await cp.post_agent_execute(temp)

    assert len(keys(kv)) == 1
    assert kv._store[blob_key] == blob_before

    set_msgs(writer, ["q", "a1", "a2"])
    await cp.save_agent_step(writer, 1, query="q")
    assert [d.kind for d in load(kv, keys(kv)[-1]).context] == ["append"]


@pytest.mark.asyncio
async def test_post_after_end_saves_blob_then_clears_records():
    kv = MockKVStore()
    cp = PersistenceCheckpointer(kv)
    session = make_session()
    cp.begin_agent_steps(session)
    set_msgs(session, ["q"])
    await cp.save_agent_step(session, 0, query="q")
    await cp.end_agent_steps(session, interrupted=False)

    await cp.post_agent_execute(session)

    assert keys(kv) == []
    assert await cp._agent_storage.exists(session) is True


@pytest.mark.asyncio
async def test_post_does_not_fail_when_clearing_steps_fails(monkeypatch):
    """A durable blob wins: a cleanup failure must not fail the finished task."""
    kv = MockKVStore()
    cp = PersistenceCheckpointer(kv)
    session = make_session()
    cp.begin_agent_steps(session)
    set_msgs(session, ["q"])
    await cp.save_agent_step(session, 0, query="q")
    await cp.end_agent_steps(session, interrupted=False)

    async def broken_clear(*args, **kwargs):
        raise OSError("checkpoint database unavailable")

    monkeypatch.setattr(cp._step_storage, "clear", broken_clear)

    await cp.post_agent_execute(session)

    assert await cp._agent_storage.exists(session) is True
    assert keys(kv) != []


@pytest.mark.asyncio
async def test_post_after_end_keeps_records_when_blob_serialization_fails(monkeypatch):
    kv = MockKVStore()
    cp = PersistenceCheckpointer(kv)
    session = make_session()
    cp.begin_agent_steps(session)
    set_msgs(session, ["q"])
    await cp.save_agent_step(session, 0, query="q")
    await cp.end_agent_steps(session, interrupted=False)
    monkeypatch.setattr(cp._agent_storage, "_serialize_state", lambda state: None)

    await cp.post_agent_execute(session)

    assert len(keys(kv)) >= 1


@pytest.mark.asyncio
async def test_post_on_interrupted_saves_blob_then_clears_records():
    kv = MockKVStore()
    cp = PersistenceCheckpointer(kv)
    session = make_session()
    cp.begin_agent_steps(session)
    set_msgs(session, ["q"])
    await cp.save_agent_step(session, 0, query="q")
    await cp.end_agent_steps(session, interrupted=True)
    set_msgs(session, ["q", "a1"])

    # The HITL hook itself only records the interrupt; the round-end commit is
    # what merges the pending state into the blob.
    assert await cp._agent_storage.exists(session) is False
    assert [load(kv, k).kind for k in keys(kv)] == ["step", "interrupt"]

    await cp.post_agent_execute(session)

    assert keys(kv) == []
    assert await cp._agent_storage.exists(session) is True

    reader = make_session()
    restarted = PersistenceCheckpointer(kv)
    await restarted.pre_agent_execute(reader, None)
    assert contents(reader) == ["q", "a1"]
    assert restarted.peek_agent_step_resume(reader) is None


@pytest.mark.asyncio
async def test_interrupt_post_replaces_stale_blob_with_pending_state():
    kv = MockKVStore()
    cp = PersistenceCheckpointer(kv)
    session = make_session()

    # A previous request left its completed state in the blob.
    set_msgs(session, ["old-q", "old-a1"])
    await cp.post_agent_execute(session)
    assert await cp._agent_storage.exists(session) is True

    # The current request completes one step, then stops for confirmation.
    assert cp.begin_agent_steps(session) is None
    set_msgs(session, ["new-q", "new-a1"])
    session.state().update_global({"pending_tool": "call_0"})
    await cp.save_agent_step(session, 0, query="new-q")
    await cp.end_agent_steps(session, interrupted=True)

    await cp.post_agent_execute(session)

    assert keys(kv) == []
    reader = make_session()
    restarted = PersistenceCheckpointer(kv)
    await restarted.pre_agent_execute(reader, None)
    assert contents(reader) == ["new-q", "new-a1"]
    assert reader.state().get_global("pending_tool") == "call_0"
    assert restarted.peek_agent_step_resume(reader) is None


@pytest.mark.asyncio
async def test_request_two_steps_replay_over_request_one_blob():
    kv = MockKVStore()
    cp = PersistenceCheckpointer(kv)
    session = make_session()

    # Request 1 stops for confirmation and is merged into the blob.
    cp.begin_agent_steps(session)
    set_msgs(session, ["q1", "a1"])
    await cp.save_agent_step(session, 0, query="q1")
    await cp.end_agent_steps(session, interrupted=True)
    await cp.post_agent_execute(session)
    assert keys(kv) == []
    assert await cp._agent_storage.exists(session) is True

    # Request 2 starts from an empty step track and appends from seq 0.
    assert cp.begin_agent_steps(session) is None
    set_msgs(session, ["q2", "a2-0"])
    await cp.save_agent_step(session, 0, query="q2")
    set_msgs(session, ["q2", "a2-0", "a2-1"])
    await cp.save_agent_step(session, 1, query="q2")

    assert [load(kv, k).seq for k in keys(kv)] == [0, 1]

    reader = make_session()
    restarted = PersistenceCheckpointer(kv)
    await restarted.pre_agent_execute(reader, None)

    # Request 1's blob restores first; request 2's steps replay over it.
    assert contents(reader) == ["q2", "a2-0", "a2-1"]
    assert restarted.peek_agent_step_resume(reader) == StepResume(iteration=1, query="q2")


@pytest.mark.asyncio
async def test_final_record_recovers_idle_and_next_commit_clears():
    kv = MockKVStore()
    cp = PersistenceCheckpointer(kv)
    session = make_session()
    cp.begin_agent_steps(session)
    set_msgs(session, ["q", "a1"])
    await cp.save_agent_step(session, 0, query="q", final=True)

    reader = make_session()
    restarted = PersistenceCheckpointer(kv)
    await restarted.pre_agent_execute(reader, None)

    assert restarted._step_storage.status(reader) == "idle"
    assert restarted.peek_agent_step_resume(reader) is None
    assert contents(reader) == ["q", "a1"]

    await restarted.post_agent_execute(reader)
    assert keys(kv) == []


@pytest.mark.asyncio
async def test_release_clears_step_records():
    kv = MockKVStore()
    cp = PersistenceCheckpointer(kv)
    session = make_session()
    cp.begin_agent_steps(session)
    set_msgs(session, ["q"])
    await cp.save_agent_step(session, 0, query="q")

    await cp.release("s1", "agent-1")

    assert keys(kv) == []


@pytest.mark.asyncio
async def test_session_wrapper_and_inmemory_defaults():
    kv = MockKVStore()
    cp = PersistenceCheckpointer(kv)
    original = CheckpointerFactory._default_checkpointer
    try:
        CheckpointerFactory.set_default_checkpointer(cp)
        session = create_agent_session(
            session_id="s-wrap", card=AgentCard(id="agent-wrap", name="wrap")
        )
        assert session.begin_agent_steps() is None
        assert session.peek_agent_step_resume() is None
        session.update_state({
            "context": {"cid": {"messages": [UserMessage(content="q")], "offload_messages": {}}}
        })
        await session.save_agent_step(0, query="q")
        await session.end_agent_steps(interrupted=False)
        assert [load(kv, k).kind for k in keys(kv, "s-wrap", "agent-wrap")] == ["step", "final"]
    finally:
        CheckpointerFactory.set_default_checkpointer(original)

    memory = InMemoryCheckpointer()
    fake = Mock()
    assert memory.begin_agent_steps(fake) is None
    assert memory.peek_agent_step_resume(fake) is None
    await memory.save_agent_step(fake, 0, query="q")
    await memory.save_agent_step(fake, 0, query="q", final=True)
    await memory.end_agent_steps(fake, interrupted=True)
    await memory.end_agent_steps(fake, interrupted=False)


def test_namespace_constant_is_stable():
    assert SESSION_NAMESPACE_AGENT_STEP == "agent-step"


class _FakeResult:
    def __init__(self, value):
        self._value = value

    def scalar(self):
        return self._value


class _FakeConnection:
    def __init__(self, value, fail=False):
        self._value = value
        self._fail = fail

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def execute(self, statement):
        assert isinstance(statement, TextClause)
        return _FakeResult(self._value)


class _FakeEngine:
    def __init__(self, dialect, value=None, fail=False):
        self.dialect = SimpleNamespace(name=dialect)
        self._value = value
        self._fail = fail

    def connect(self):
        if self._fail:
            raise RuntimeError("boom")
        return _FakeConnection(self._value)


@pytest.mark.asyncio
async def test_provider_sqlite_uses_full_synchronous(tmp_path):
    cp = await PersistenceCheckpointerProvider().create(
        {"db_type": "sqlite", "db_path": str(tmp_path / "checkpoint")}
    )
    try:
        async with cp._kv_store.engine.connect() as conn:
            assert (await conn.execute(text("PRAGMA synchronous"))).scalar() == 2
    finally:
        await cp._kv_store.engine.dispose()


@pytest.mark.asyncio
async def test_provider_external_sqlite_engine_uses_full_synchronous(tmp_path):
    """A host-supplied SQLite engine gets the same fsync premise as our own."""
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'external.db'}")

    @event.listens_for(engine.sync_engine, "connect")
    def _set_normal(dbapi_conn, _connection_record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.close()

    cp = await PersistenceCheckpointerProvider().create(
        {"db_type": "sqlite", "db_client": engine}
    )
    try:
        async with cp._kv_store.engine.connect() as conn:
            assert (await conn.execute(text("PRAGMA synchronous"))).scalar() == 2
    finally:
        await cp._kv_store.engine.dispose()


@pytest.mark.parametrize("dialect,value,ok", [
    ("mysql", 1, True),
    ("mysql", 2, False),
    ("postgresql", "on", True),
    ("postgresql", "local", True),
    ("postgresql", "off", False),
    ("postgresql", "remote_write", False),
    ("postgresql", "remote_apply", False),
    ("sqlite", None, True),
])
@pytest.mark.asyncio
async def test_commit_durability_issue(dialect, value, ok):
    assert (await _commit_durability_issue(_FakeEngine(dialect, value)) is None) is ok


@pytest.mark.asyncio
async def test_commit_durability_issue_reports_read_failure():
    issue = await _commit_durability_issue(_FakeEngine("mysql", fail=True))
    assert issue.startswith("cannot read commit durability setting")


@pytest.mark.asyncio
async def test_release_session_only_clears_its_own_step_records(tmp_path):
    """Session-level release must not ride the LIKE wildcard into other sessions.

    ``delete_by_prefix`` compiles the prefix into ``LIKE 'a_b:%'``, where ``_``
    matches any character, so ``axb``'s records would be deleted too.
    """
    from sqlalchemy.ext.asyncio import create_async_engine

    from openjiuwen.core.foundation.store import DbBasedKVStore

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'kv.db'}")
    kv = DbBasedKVStore(engine)
    try:
        cp = PersistenceCheckpointer(kv)
        for sid in ("a_b", "axb"):
            session = make_session(sid, "agent-1")
            set_msgs(session, ["q"])
            cp.begin_agent_steps(session)
            await cp.save_agent_step(session, 0, query="q")

        await cp.release("a_b")

        remaining = await kv.get_by_prefix("a")
        assert sorted(remaining) == ["axb:agent-step:agent-1:" + "0" * 20]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_session_exists_does_not_match_like_wildcards(tmp_path):
    """``_`` in a session id is a LIKE wildcard; existence must still be exact."""
    from sqlalchemy.ext.asyncio import create_async_engine

    from openjiuwen.core.foundation.store import DbBasedKVStore

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'kv.db'}")
    kv = DbBasedKVStore(engine)
    try:
        cp = PersistenceCheckpointer(kv)
        session = make_session("axb", "agent-1")
        set_msgs(session, ["q"])
        cp.begin_agent_steps(session)
        await cp.save_agent_step(session, 0, query="q")

        assert await cp.session_exists("a_b") is False
        assert await cp.session_exists("axb") is True
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_card_less_session_lifecycle_is_a_noop():
    """The checkpointer must not require an agent card on its lifecycle hooks."""
    kv = MockKVStore()
    cp = PersistenceCheckpointer(kv)
    session = AgentSession(session_id="s-nocard", config=Config())

    await cp.pre_agent_execute(session, None)
    await cp.interrupt_agent_execute(session)
    await cp.post_agent_execute(session)

    assert kv._store == {}


@pytest.mark.asyncio
async def test_active_commit_keeps_unfinished_context_out_of_replay() -> None:
    """Persist usage while replay still starts from the last completed context."""
    kv = MockKVStore()
    cp = PersistenceCheckpointer(kv)
    writer = make_session()
    cp.begin_agent_steps(writer)
    set_msgs(writer, ["q", "completed"])
    await cp.save_agent_step(writer, 2, query="q")
    set_msgs(writer, ["q", "completed", "unfinished tool call"])
    writer.state().update_global({"usage": 24})
    await cp.post_agent_execute(writer)
    reader = make_session()
    restarted = PersistenceCheckpointer(kv)
    await restarted.pre_agent_execute(reader, None)
    assert reader.state().get_global("usage") == 24
    assert contents(reader) == ["q", "completed"]
    assert restarted.peek_agent_step_resume(reader) == StepResume(iteration=2, query="q")


@pytest.mark.asyncio
async def test_overlapping_state_commit_and_step_append_use_distinct_records() -> None:
    """An in-flight KV write must not let the next writer reuse its sequence."""
    import asyncio

    kv = MockKVStore()
    cp = PersistenceCheckpointer(kv)
    writer = make_session()
    cp.begin_agent_steps(writer)
    await cp.save_agent_step(writer, 0, query="q")
    entered = asyncio.Event()
    release = asyncio.Event()
    original_set = kv.set

    async def gated_set(key: str, value: str | bytes) -> None:
        if key.endswith("00000000000000000001"):
            entered.set()
            await release.wait()
        await original_set(key, value)

    kv.set = gated_set
    writer.state().update_global({"usage": 24})
    committing = asyncio.create_task(cp.post_agent_execute(writer))
    await asyncio.wait_for(entered.wait(), timeout=1)
    appending = asyncio.create_task(cp.save_agent_step(writer, 1, query="q"))
    release.set()
    await asyncio.gather(committing, appending)
    assert len(keys(kv)) == 3
    reader = make_session()
    restarted = PersistenceCheckpointer(kv)
    await restarted.pre_agent_execute(reader, None)
    assert reader.state().get_global("usage") == 24
    assert restarted.peek_agent_step_resume(reader).iteration == 1
