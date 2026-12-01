# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Concurrency tests for the SQLite team database.

Covers the write-serialisation model added to fight ``QueuePool limit``
pool exhaustion under multi-member in-process workloads: WAL + NORMAL
pragmas, a process-wide write lock (``DbSessions``), batched mark-read,
and the locked-database retry helper.
"""

import asyncio
import contextlib

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from openjiuwen.agent_teams.context import reset_session_id, set_session_id
from openjiuwen.agent_teams.schema.status import MemberStatus, TaskStatus
from openjiuwen.agent_teams.tools.database import (
    DatabaseConfig,
    DatabaseType,
    TeamDatabase,
)
from openjiuwen.agent_teams.tools.database.engine import DbSessions, retry_on_locked, retry_on_transient
from openjiuwen.core.single_agent import AgentCard


@pytest_asyncio.fixture
async def file_db(tmp_path):
    """Initialized file-backed SQLite db (WAL enabled, unlike ``:memory:``)."""
    token = set_session_id("pool_session")
    config = DatabaseConfig(
        db_type=DatabaseType.SQLITE,
        connection_string=str(tmp_path / "team.db"),
    )
    database = TeamDatabase(config)
    try:
        await database.initialize()
        yield database
    finally:
        await database.close()
        reset_session_id(token)


@pytest.mark.asyncio
@pytest.mark.level0
async def test_sqlite_pragmas_enable_wal_normal_sync_and_read_tuning(file_db: TeamDatabase) -> None:
    """A file-backed db runs WAL + NORMAL plus the read / I/O tuning pragmas."""
    async with file_db.session_local() as session:
        journal_mode = (await session.execute(text("PRAGMA journal_mode"))).scalar()
        synchronous = (await session.execute(text("PRAGMA synchronous"))).scalar()
        temp_store = (await session.execute(text("PRAGMA temp_store"))).scalar()
        cache_size = (await session.execute(text("PRAGMA cache_size"))).scalar()
        mmap_size = (await session.execute(text("PRAGMA mmap_size"))).scalar()
    assert journal_mode == "wal"
    # SQLite synchronous levels: 0=OFF, 1=NORMAL, 2=FULL, 3=EXTRA.
    assert synchronous == 1
    # temp_store levels: 0=DEFAULT, 1=FILE, 2=MEMORY.
    assert temp_store == 2
    assert cache_size == -65536
    assert mmap_size == 268435456


@pytest.mark.asyncio
@pytest.mark.level0
async def test_file_db_splits_read_and_write_engines(file_db: TeamDatabase) -> None:
    """File-backed SQLite runs a separate reader pool from the single writer."""
    assert file_db.engine is not None
    assert file_db.read_engine is not None
    assert file_db.read_engine is not file_db.engine
    assert file_db.read_session_local is not file_db.session_local


@pytest.mark.asyncio
@pytest.mark.level0
async def test_reader_connection_uses_smaller_cache(file_db: TeamDatabase) -> None:
    """Reader connections carry the small per-connection cache (default 8 MiB)."""
    async with file_db.read_session_local() as session:
        cache_size = (await session.execute(text("PRAGMA cache_size"))).scalar()
    # read_cache_size_kb default 8192 -> negative KiB form.
    assert cache_size == -8192


@pytest.mark.asyncio
@pytest.mark.level0
async def test_memory_db_shares_single_engine(tmp_path) -> None:
    """A :memory: db cannot split — read/write share one StaticPool engine."""
    token = set_session_id("mem_split_session")
    database = TeamDatabase(DatabaseConfig(db_type=DatabaseType.SQLITE, connection_string=":memory:"))
    try:
        await database.initialize()
        assert database.engine is not None
        assert database.read_engine is database.engine
        assert database.read_session_local is database.session_local
    finally:
        await database.close()
        reset_session_id(token)


@pytest.mark.asyncio
@pytest.mark.level0
@pytest.mark.parametrize("memory_db", [False, True], ids=["file_db", "memory_db"])
async def test_member_ready_commit_survives_concurrent_read(tmp_path, monkeypatch, memory_db) -> None:
    """A concurrent roster read cannot roll back a successful member CAS."""
    connection = ":memory:" if memory_db else str(tmp_path / "restart.db")
    database = TeamDatabase(DatabaseConfig(connection_string=connection))
    token = set_session_id("restart_claim")
    commit_waiting = asyncio.Event()
    allow_commit = asyncio.Event()
    started_reading = asyncio.Event()
    commit = AsyncSession.commit

    async def delay_commit(session):
        commit_waiting.set()
        await allow_commit.wait()
        await commit(session)

    async def read_member():
        started_reading.set()
        return await database.member.get_member("worker", "team")

    try:
        await database.initialize()
        assert await database.team.create_team("team", "Team", "leader")
        assert await database.member.create_member("worker", "team", "Worker", "{}", MemberStatus.RESTARTING.value)
        monkeypatch.setattr(AsyncSession, "commit", delay_commit)

        writer = asyncio.create_task(database.member.try_transition_member_status(
            "worker", "team", MemberStatus.RESTARTING, MemberStatus.READY,
        ))
        reader = None
        try:
            await asyncio.wait_for(commit_waiting.wait(), timeout=2)
            reader = asyncio.create_task(read_member())
            await asyncio.wait_for(started_reading.wait(), timeout=2)
            if memory_db:
                done, _ = await asyncio.wait({reader}, timeout=0.1)
                assert not done
            else:
                assert (await asyncio.wait_for(reader, timeout=2)).status == MemberStatus.RESTARTING.value
        finally:
            allow_commit.set()
            await asyncio.wait_for(writer, timeout=2)
            if reader is not None and not reader.done():
                await asyncio.wait_for(reader, timeout=2)

        assert writer.result()
        if memory_db:
            assert reader.result().status == MemberStatus.READY.value
        assert (await database.member.get_member("worker", "team")).status == MemberStatus.READY.value
    finally:
        await database.close()
        reset_session_id(token)


@pytest.mark.asyncio
@pytest.mark.level1
async def test_pool_and_cache_knobs_are_honored(tmp_path) -> None:
    """DatabaseConfig pool / cache knobs flow through to the engines."""
    token = set_session_id("knob_session")
    config = DatabaseConfig(
        db_type=DatabaseType.SQLITE,
        connection_string=str(tmp_path / "team.db"),
        read_pool_size=3,
        read_cache_size_kb=4096,
        write_cache_size_kb=32768,
    )
    database = TeamDatabase(config)
    try:
        await database.initialize()
        assert database.read_engine.pool.size() == 3
        async with database.read_session_local() as session:
            read_cache = (await session.execute(text("PRAGMA cache_size"))).scalar()
        async with database.session_local() as session:
            write_cache = (await session.execute(text("PRAGMA cache_size"))).scalar()
        assert read_cache == -4096
        assert write_cache == -32768
    finally:
        await database.close()
        reset_session_id(token)


@pytest.mark.asyncio
@pytest.mark.level1
async def test_default_config_keeps_in_commit_autocheckpoint(file_db: TeamDatabase) -> None:
    """Default (wal_checkpoint_interval_s=0): no background task, autocheckpoint=1000."""
    assert file_db._checkpoint_task is None
    async with file_db.session_local() as session:
        writer_ckpt = (await session.execute(text("PRAGMA wal_autocheckpoint"))).scalar()
    assert writer_ckpt == 1000


@pytest.mark.asyncio
@pytest.mark.level1
async def test_background_checkpointer_moves_checkpoint_off_write_path(tmp_path) -> None:
    """wal_checkpoint_interval_s>0 disables the writer's in-commit checkpoint.

    The writer connection reports ``wal_autocheckpoint=0`` (so no commit ever
    stalls on a checkpoint) while a background task drives PASSIVE checkpoints;
    the reader keeps the configured threshold. ``close()`` cancels the task.
    """
    token = set_session_id("ckpt_session")
    config = DatabaseConfig(
        db_type=DatabaseType.SQLITE,
        connection_string=str(tmp_path / "team.db"),
        wal_checkpoint_interval_s=0.05,
    )
    database = TeamDatabase(config)
    try:
        await database.initialize()
        assert database._checkpoint_task is not None
        assert not database._checkpoint_task.done()

        async with database.session_local() as session:
            writer_ckpt = (await session.execute(text("PRAGMA wal_autocheckpoint"))).scalar()
        async with database.read_session_local() as session:
            reader_ckpt = (await session.execute(text("PRAGMA wal_autocheckpoint"))).scalar()
        assert writer_ckpt == 0
        assert reader_ckpt == 1000

        # The loop ticks at least once without crashing.
        await asyncio.sleep(0.12)
        assert not database._checkpoint_task.done()
    finally:
        await database.close()
        reset_session_id(token)
    assert database._checkpoint_task is None


@pytest.mark.asyncio
@pytest.mark.level0
async def test_concurrent_claims_do_not_exhaust_pool(file_db: TeamDatabase) -> None:
    """More concurrent writers than pool_size must all succeed, not time out."""
    team = "team1"
    await file_db.team.create_team(team, "Team 1", "leader")
    count = 12  # > pool_size (5)
    for i in range(count):
        await file_db.task.create_task(f"task{i}", team, f"Task {i}", "content", TaskStatus.PENDING.value)

    results = await asyncio.gather(
        *[file_db.task.claim_task(f"task{i}", f"m{i}") for i in range(count)]
    )
    assert all(results)


@pytest.mark.asyncio
@pytest.mark.level0
async def test_concurrent_claim_same_task_single_winner(file_db: TeamDatabase) -> None:
    """Racing claims on ONE pending task: the CAS lets exactly one win.

    Guards the single-statement claim (WHERE assignee IS NULL AND status =
    pending): only the first caller matches the row, later callers see it no
    longer pending and get rowcount 0, so exactly one True comes back.
    """
    team = "team1"
    await file_db.team.create_team(team, "Team 1", "leader")
    await file_db.task.create_task("t1", team, "T1", "content", TaskStatus.PENDING.value)

    results = await asyncio.gather(
        *[file_db.task.claim_task("t1", f"m{i}") for i in range(10)]
    )
    assert sum(results) == 1

    task = await file_db.task.get_task("t1")
    assert task.status == TaskStatus.IN_PROGRESS.value
    assert task.assignee is not None


@pytest.mark.asyncio
@pytest.mark.level0
async def test_concurrent_create_messages_succeed(file_db: TeamDatabase) -> None:
    """High-frequency concurrent message writes do not exhaust the pool."""
    team = "team1"
    await file_db.team.create_team(team, "Team 1", "leader")
    await file_db.member.create_member("m1", team, "M1", "{}", MemberStatus.UNSTARTED.value)
    count = 16
    results = await asyncio.gather(
        *[
            file_db.message.create_message(f"msg{i}", team, "leader", f"content{i}", to_member_name="m1")
            for i in range(count)
        ]
    )
    assert all(results)


@pytest.mark.asyncio
@pytest.mark.level1
async def test_write_lock_serializes_writes(file_db: TeamDatabase) -> None:
    """``DbSessions.write`` holds a process-wide lock: writers never overlap."""
    sessions = DbSessions(file_db.session_local)
    order: list[tuple[str, int]] = []

    async def writer(i: int) -> None:
        async with sessions.write():
            order.append(("enter", i))
            await asyncio.sleep(0.05)
            order.append(("exit", i))

    await asyncio.gather(writer(1), writer(2), writer(3))

    # Serialised: each enter is immediately followed by its own exit.
    assert len(order) == 6
    for idx in range(0, len(order), 2):
        assert order[idx][0] == "enter"
        assert order[idx + 1][0] == "exit"
        assert order[idx][1] == order[idx + 1][1]


@pytest.mark.asyncio
@pytest.mark.level1
async def test_reads_run_concurrently(file_db: TeamDatabase) -> None:
    """``DbSessions.read`` takes no write lock, so reads overlap."""
    sessions = DbSessions(file_db.session_local)
    active = 0
    peak = 0

    async def reader() -> None:
        nonlocal active, peak
        async with sessions.read():
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.05)
            active -= 1

    await asyncio.gather(*[reader() for _ in range(3)])
    assert peak >= 2


@pytest.mark.asyncio
@pytest.mark.level0
async def test_mark_messages_read_batch_direct_and_broadcast(file_db: TeamDatabase) -> None:
    """Batch mark covers direct (is_read) and broadcast (watermark) in one call."""
    team = "team1"
    await file_db.team.create_team(team, "Team 1", "leader")
    await file_db.member.create_member("m1", team, "M1", "{}", MemberStatus.UNSTARTED.value)
    await file_db.message.create_message("d1", team, "leader", "hi1", to_member_name="m1")
    await file_db.message.create_message("d2", team, "leader", "hi2", to_member_name="m1")
    await file_db.message.create_message("b1", team, "leader", "all", broadcast=True)

    marked = await file_db.message.mark_messages_read(["d1", "d2", "b1"], "m1")
    assert marked == 3

    assert (await file_db.message.get_message("d1")).is_read is True
    assert (await file_db.message.get_message("d2")).is_read is True
    unread_broadcast = await file_db.message.get_broadcast_messages(team, "m1", unread_only=True)
    assert unread_broadcast == []


@pytest.mark.asyncio
@pytest.mark.level0
async def test_mark_messages_read_batch_multiple_broadcasts(file_db: TeamDatabase) -> None:
    """Two broadcasts in one DAO batch collapse to a single watermark row.

    Regression: the broadcast branch INSERTs the (member, team) watermark row
    on first sight. The session runs autoflush=False, so before the fix a
    second broadcast in the same transaction did not see the pending INSERT,
    re-inserted the same PK, and the commit raised an ``IntegrityError`` on
    the UNIQUE (member_name, team_name) constraint. The manager layer now
    collapses broadcasts before the DAO, but the DAO must stay safe on its
    own for direct callers — hence this test drives the DAO directly.
    """
    team = "team1"
    await file_db.team.create_team(team, "Team 1", "leader")
    await file_db.member.create_member("m1", team, "M1", "{}", MemberStatus.UNSTARTED.value)
    await file_db.message.create_message("b1", team, "leader", "all-1", broadcast=True)
    await file_db.message.create_message("b2", team, "leader", "all-2", broadcast=True)

    marked = await file_db.message.mark_messages_read(["b1", "b2"], "m1")
    assert marked == 2
    assert await file_db.message.get_broadcast_messages(team, "m1", unread_only=True) == []


@pytest.mark.asyncio
@pytest.mark.level0
async def test_concurrent_mark_broadcast_read_no_integrity_error(file_db: TeamDatabase) -> None:
    """Two concurrent broadcast read-marks for the same (member, team) must
    not raise ``IntegrityError`` on the composite PK.

    Regression for the upsert fix: under READ COMMITTED (the engine's pinned
    isolation level) a zero-row ``SELECT ... FOR UPDATE`` acquires no gap
    lock, so two concurrent ``mark_message_read`` calls for the same member
    both see ``read_status is None`` and both INSERT. Before the upsert fix
    the loser hit ``IntegrityError`` on the UNIQUE (member_name, team_name)
    constraint, and ``retry_on_locked`` does not catch it, so it bubbled up
    and aborted the mailbox drain. The dialect-aware upsert (INSERT ... ON
    CONFLICT DO NOTHING / ON DUPLICATE KEY UPDATE) makes the loser's INSERT
    a no-op (SQLite/PG) or an in-place seed (MySQL); both calls succeed and
    the watermark ends at the newest broadcast timestamp.
    """
    team = "team1"
    await file_db.team.create_team(team, "Team 1", "leader")
    await file_db.member.create_member("m1", team, "M1", "{}", MemberStatus.UNSTARTED.value)
    await file_db.message.create_message("b1", team, "leader", "all-1", broadcast=True)
    await file_db.message.create_message("b2", team, "leader", "all-2", broadcast=True)

    # Drive two concurrent single-message marks against the same member.
    # Both hit the row-does-not-exist INSERT branch for the watermark row.
    results = await asyncio.gather(
        file_db.message.mark_message_read("b1", "m1"),
        file_db.message.mark_message_read("b2", "m1"),
        return_exceptions=True,
    )
    for r in results:
        assert not isinstance(r, Exception), f"concurrent mark raised: {r!r}"
    assert list(results) == [True, True]

    # The watermark advances to the newer broadcast; both should be read.
    unread = await file_db.message.get_broadcast_messages(team, "m1", unread_only=True)
    assert unread == []


@pytest.mark.asyncio
@pytest.mark.level1
async def test_mark_messages_read_skips_missing(file_db: TeamDatabase) -> None:
    """Missing ids are skipped; the count reflects only applied marks."""
    team = "team1"
    await file_db.team.create_team(team, "Team 1", "leader")
    await file_db.member.create_member("m1", team, "M1", "{}", MemberStatus.UNSTARTED.value)
    await file_db.message.create_message("d1", team, "leader", "hi", to_member_name="m1")

    marked = await file_db.message.mark_messages_read(["d1", "does-not-exist"], "m1")
    assert marked == 1
    assert (await file_db.message.get_message("d1")).is_read is True


@pytest.mark.asyncio
@pytest.mark.level1
async def test_mark_messages_read_empty_is_noop(file_db: TeamDatabase) -> None:
    """An empty id list returns zero without opening a transaction."""
    assert await file_db.message.mark_messages_read([], "m1") == 0


@pytest.mark.asyncio
@pytest.mark.level0
async def test_nested_write_no_deadlock(file_db: TeamDatabase) -> None:
    """A public write that delegates to another write must not self-deadlock.

    ``verify_and_fix_task_consistency`` delegates to
    ``_verify_and_fix_blocked_tasks``; only the latter opens the write
    session, so the non-reentrant lock is acquired once. A regression
    (double acquire) would hang, which ``wait_for`` surfaces as a timeout.
    """
    team = "team1"
    await file_db.team.create_team(team, "Team 1", "leader")
    await file_db.task.create_task("base", team, "Base", "content", TaskStatus.BLOCKED.value)

    refreshed = await asyncio.wait_for(
        file_db.task.verify_and_fix_task_consistency(team),
        timeout=5.0,
    )
    # The blocked task has no unresolved edges, so the sweep flips it back
    # to PENDING — proving the delegated write completed without deadlock.
    assert [t.task_id for t in refreshed] == ["base"]


@pytest.mark.asyncio
@pytest.mark.level1
async def test_retry_on_locked_returns_fallback_after_exhaustion(monkeypatch) -> None:
    """A persistently locked op exhausts attempts and returns the fallback."""
    import openjiuwen.agent_teams.tools.database.engine as engine_module

    monkeypatch.setattr(engine_module, "_DB_RETRY_BASE_DELAY", 0.0)
    calls = 0

    async def op() -> bool:
        nonlocal calls
        calls += 1
        raise OperationalError("stmt", {}, Exception("database is locked"))

    result = await retry_on_locked(op, on_locked_result=False, label="test_op")
    assert result is False
    assert calls == engine_module._DB_RETRY_ATTEMPTS


@pytest.mark.asyncio
@pytest.mark.level1
async def test_retry_on_locked_succeeds_first_try() -> None:
    """A succeeding op runs exactly once and returns its value."""
    calls = 0

    async def op() -> str:
        nonlocal calls
        calls += 1
        return "ok"

    result = await retry_on_locked(op, on_locked_result="fallback", label="test_op")
    assert result == "ok"
    assert calls == 1


@pytest.mark.asyncio
@pytest.mark.level1
async def test_retry_on_locked_retries_pool_timeout(monkeypatch) -> None:
    """A pool-exhausted op (QueuePool checkout TimeoutError) is retried, not raised.

    Under burst write concurrency several writers can race for the small
    write pool at once; a write checkout can hit ``QueuePool limit of size N
    overflow 0 reached`` (``sqlalchemy.exc.TimeoutError``). That contention
    is transient — a checked-out connection frees up shortly — so
    ``retry_on_locked`` must back off and retry it just like a locked DB,
    instead of letting it bubble up and crash the member.
    """
    from sqlalchemy.exc import TimeoutError as SATimeoutError

    import openjiuwen.agent_teams.tools.database.engine as engine_module

    monkeypatch.setattr(engine_module, "_DB_RETRY_BASE_DELAY", 0.0)
    calls = 0

    async def op() -> bool:
        nonlocal calls
        calls += 1
        raise SATimeoutError("QueuePool limit of size 2 overflow 0 reached")

    result = await retry_on_locked(op, on_locked_result=False, label="test_op")
    assert result is False
    assert calls == engine_module._DB_RETRY_ATTEMPTS


@pytest.mark.asyncio
@pytest.mark.level1
async def test_retry_on_locked_recovers_after_transient_pool_timeout(monkeypatch) -> None:
    """A pool timeout that clears on retry succeeds and returns the real value."""
    from sqlalchemy.exc import TimeoutError as SATimeoutError

    import openjiuwen.agent_teams.tools.database.engine as engine_module

    monkeypatch.setattr(engine_module, "_DB_RETRY_BASE_DELAY", 0.0)
    calls = 0

    async def op() -> str:
        nonlocal calls
        calls += 1
        if calls < 2:
            raise SATimeoutError("QueuePool limit of size 2 overflow 0 reached")
        return "delivered"

    result = await retry_on_locked(op, on_locked_result="fallback", label="test_op")
    assert result == "delivered"
    assert calls == 2


@pytest.mark.asyncio
@pytest.mark.level1
async def test_retry_on_transient_retries_watchdog_timeout_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ``DbSessions`` watchdog ``TimeoutError`` is transient and retried."""
    import openjiuwen.agent_teams.tools.database.engine as engine_module

    monkeypatch.setattr(engine_module, "_DB_RETRY_BASE_DELAY", 0.0)
    calls = 0

    async def op() -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TimeoutError("DbSessions.write() exceeded the watchdog")
        return "ready"

    assert await retry_on_transient(op, label="test_op") == "ready"
    assert calls == 2


@pytest.mark.asyncio
@pytest.mark.level1
async def test_retry_on_transient_caps_watchdog_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each watchdog hit already waited the full watchdog, so it is retried only once.

    Keeps a wedged driver from stalling a caller (e.g. leader activation) for
    ``_DB_RETRY_ATTEMPTS`` full watchdog periods before the error surfaces.
    """
    import openjiuwen.agent_teams.tools.database.engine as engine_module

    monkeypatch.setattr(engine_module, "_DB_RETRY_BASE_DELAY", 0.0)
    calls = 0

    async def op() -> None:
        nonlocal calls
        calls += 1
        raise TimeoutError(f"DbSessions.write() exceeded the watchdog (attempt {calls})")

    with pytest.raises(TimeoutError, match=f"attempt {engine_module._WATCHDOG_RETRY_ATTEMPTS}"):
        await retry_on_transient(op, label="test_op")
    assert calls == engine_module._WATCHDOG_RETRY_ATTEMPTS
    assert engine_module._WATCHDOG_RETRY_ATTEMPTS < engine_module._DB_RETRY_ATTEMPTS


@pytest.mark.asyncio
@pytest.mark.level1
async def test_retry_on_transient_raises_last_error_after_exhaustion(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unlike ``retry_on_locked`` there is no fallback: the last error propagates."""
    from sqlalchemy.exc import TimeoutError as SATimeoutError

    import openjiuwen.agent_teams.tools.database.engine as engine_module

    monkeypatch.setattr(engine_module, "_DB_RETRY_BASE_DELAY", 0.0)
    calls = 0

    async def op() -> None:
        nonlocal calls
        calls += 1
        raise SATimeoutError(f"QueuePool limit reached (attempt {calls})")

    with pytest.raises(SATimeoutError, match=f"attempt {engine_module._DB_RETRY_ATTEMPTS}"):
        await retry_on_transient(op, label="test_op")
    assert calls == engine_module._DB_RETRY_ATTEMPTS


@pytest.mark.asyncio
@pytest.mark.level1
async def test_retry_on_transient_retries_lock_contention(monkeypatch: pytest.MonkeyPatch) -> None:
    """``database is locked`` is contention: backing off lets the other writer finish."""
    import sqlite3

    from sqlalchemy.exc import OperationalError

    import openjiuwen.agent_teams.tools.database.engine as engine_module

    monkeypatch.setattr(engine_module, "_DB_RETRY_BASE_DELAY", 0.0)
    calls = 0

    async def op() -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OperationalError("CREATE TABLE", {}, sqlite3.OperationalError("database is locked"))
        return "ready"

    assert await retry_on_transient(op, label="test_op") == "ready"
    assert calls == 2


@pytest.mark.asyncio
@pytest.mark.level1
async def test_retry_on_transient_raises_permanent_operational_error_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """A permanent ``OperationalError`` is not retried: back-off would only stall every caller."""
    import sqlite3

    from sqlalchemy.exc import OperationalError

    import openjiuwen.agent_teams.tools.database.engine as engine_module

    monkeypatch.setattr(engine_module, "_DB_RETRY_BASE_DELAY", 0.0)
    calls = 0

    async def op() -> None:
        nonlocal calls
        calls += 1
        raise OperationalError("CREATE TABLE", {}, sqlite3.OperationalError("disk I/O error"))

    with pytest.raises(OperationalError, match="disk I/O error"):
        await retry_on_transient(op, label="test_op")
    assert calls == 1


@pytest.mark.asyncio
@pytest.mark.level1
async def test_mark_messages_read_batch(file_db: TeamDatabase) -> None:
    """The batch mark-read API marks a whole mailbox drain in one call."""
    db = file_db
    await db.team.create_team(team_name="t1", display_name="T1", leader_member_name="leader")
    await db.member.create_member(
        member_name="dev",
        team_name="t1",
        display_name="dev",
        agent_card=AgentCard().model_dump_json(),
        status="ready",
    )
    await db.message.create_message(
        message_id="d1", team_name="t1", from_member_name="leader", content="a", to_member_name="dev"
    )
    await db.message.create_message(
        message_id="b1", team_name="t1", from_member_name="leader", content="all", broadcast=True
    )

    marked = await db.message.mark_messages_read(["d1", "b1", "missing"], "dev")
    assert marked == 2
    assert await db.message.has_unread_messages("t1") is False


@pytest.mark.asyncio
@pytest.mark.level0
async def test_session_ddl_runs_under_write_lock(
    file_db: TeamDatabase, monkeypatch
) -> None:
    """Bind-time DDL goes through ``DbSessions.write()`` — never ``engine.begin()``.

    Regression guard for the ``QueuePool limit of size 2`` teammate crashes:
    session-table DDL used to run on ``engine.begin()`` *outside* the write
    lock, so two teammates binding concurrently could hold BOTH write-pool
    connections while their DDL parked on the SQLite file lock; the next
    writer's checkout timed out. Asserted via a spy on the lock route — no
    real waiting involved.
    """
    from contextlib import asynccontextmanager

    import openjiuwen.agent_teams.tools.database.engine as engine_module

    entered: list[bool] = []

    real_write = engine_module.DbSessions.write

    @asynccontextmanager
    async def spy_write(self):
        entered.append(True)
        async with real_write(self) as session:
            yield session

    monkeypatch.setattr(engine_module.DbSessions, "write", spy_write)

    await file_db.create_cur_session_tables()

    # The DDL must have acquired the process-wide write lock. A regression
    # back to ``engine.begin()`` never calls ``write()`` and fails here.
    assert entered == [True]


@pytest.mark.asyncio
@pytest.mark.level0
@pytest.mark.parametrize(
    "drop",
    [
        lambda db: db.drop_cur_session_tables(),
        lambda db: db.drop_session_tables_by_id("pool_session"),
        lambda db: db.cleanup_all_runtime_state(),
        lambda db: db.force_delete_team_session("t1"),
    ],
    ids=["drop_cur", "drop_by_id", "cleanup_all", "force_delete"],
)
async def test_session_table_drops_wait_for_write_lock(file_db: TeamDatabase, drop) -> None:
    """Session-table drops serialise with bind-time DDL and DAO writes.

    Regression guard for "no such table: team_task_<hash>": drops used to run
    on a bare ``engine.begin()`` outside the write lock, so a delete / release
    could interleave with an in-flight bind or write of the same session.
    """
    async with file_db._sessions._write_lock:
        task = asyncio.create_task(drop(file_db))
        await asyncio.sleep(0.2)
        assert not task.done()
    await asyncio.wait_for(task, timeout=10)

    async with file_db.read_session_local() as session:
        rows = await session.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'team_task_%'")
        )
        assert rows.scalars().all() == []


@pytest.mark.asyncio
@pytest.mark.level0
async def test_new_session_bind_skips_migration_scan(file_db: TeamDatabase, monkeypatch) -> None:
    """A fresh bind creates the session tables on the current scheme, so the
    migration pass must treat them as "nothing to migrate" — the
    ``existing_before_create`` snapshot handed to
    ``_ensure_dynamic_table_indexes`` is empty, and the per-table
    ``get_indexes`` / ``get_columns`` PRAGMA calls are never issued.

    Regression guard for the concurrent-multi-process bind crash: the old
    full-DB ``inspector.get_table_names()`` scan paid a ``get_indexes`` PRAGMA
    per historical dynamic table and pushed bind-time DDL past the 30s
    write-lock watchdog.
    """
    import openjiuwen.agent_teams.tools.database.engine as engine_module

    # Use a session id whose tables were never created: the fixture's
    # ``initialize()`` built the *fixture* session's tables, not this one.
    token = set_session_id("newbind_session")
    try:
        calls: list[set[str]] = []
        real_migrate = engine_module._ensure_dynamic_table_indexes

        def spy_migrate(sync_conn, candidates, existing_before_create):
            calls.append(set(existing_before_create))
            return real_migrate(sync_conn, candidates, existing_before_create)

        monkeypatch.setattr(engine_module, "_ensure_dynamic_table_indexes", spy_migrate)

        await file_db.create_cur_session_tables()

        # Migrated exactly once, and on a fresh bind every candidate table is
        # newly created → none pre-existed → the snapshot is empty.
        assert len(calls) == 1
        assert calls[0] == set()
    finally:
        reset_session_id(token)


@pytest.mark.asyncio
@pytest.mark.level0
async def test_existing_session_tables_run_migration(file_db: TeamDatabase, monkeypatch) -> None:
    """When a session's tables already exist (process restart loading an old
    DB file), the migration pass runs on them — ``existing_before_create``
    contains the candidates and the legacy-structure repair executes.

    Builds a pre-existing task table on the old scheme (no composite
    ``assignee_status`` index, legacy ``assignee`` index, no ``reviewer``
    column) to stand in for a table left behind by older code, then binds the
    same session and asserts the migration rebuilt it to the current scheme.
    """
    from sqlalchemy import inspect

    import openjiuwen.agent_teams.tools.database.engine as engine_module

    token = set_session_id("oldbind_session")
    try:
        suffix = engine_module._current_session_migration_tables()[0].rsplit("_", 1)[-1]
        task_table = f"team_task_{suffix}"

        # Pre-create the task table on a deliberately old structure: standalone
        # ``assignee`` index (folded into the composite under D4), no
        # ``reviewer`` / ``review_round`` / ``max_review_rounds`` columns.
        async with file_db.engine.begin() as conn:
            await conn.execute(
                text(
                    f'CREATE TABLE "{task_table}" ('
                    "task_id TEXT PRIMARY KEY, team_name TEXT, assignee TEXT, "
                    "status TEXT, updated_at INTEGER)"
                )
            )
            await conn.execute(
                text(f'CREATE INDEX "ix_{task_table}_assignee" ON "{task_table}" (assignee)')
            )

        calls: list[set[str]] = []
        real_migrate = engine_module._ensure_dynamic_table_indexes

        def spy_migrate(sync_conn, candidates, existing_before_create):
            calls.append(set(existing_before_create))
            return real_migrate(sync_conn, candidates, existing_before_create)

        monkeypatch.setattr(engine_module, "_ensure_dynamic_table_indexes", spy_migrate)

        await file_db.create_cur_session_tables()

        # The table pre-existed, so it appears in the snapshot and gets migrated.
        assert len(calls) == 1
        assert task_table in calls[0]

        async with file_db.read_session_local() as session:
            conn = await session.connection()
            index_names = await conn.run_sync(
                lambda sc: {idx["name"] for idx in inspect(sc).get_indexes(task_table)}
            )
            # Composite ``assignee_status`` index created, legacy ``assignee`` dropped.
            assert f"ix_{task_table}_assignee_status" in index_names
            assert f"ix_{task_table}_assignee" not in index_names
            columns = await conn.run_sync(
                lambda sc: {c["name"] for c in inspect(sc).get_columns(task_table)}
            )
            # ``reviewer`` column added by the F_59 migration.
            assert "reviewer" in columns
    finally:
        reset_session_id(token)


@pytest.mark.asyncio
@pytest.mark.level0
async def test_message_migrations_only_probe_current_session_table(file_db: TeamDatabase, monkeypatch) -> None:
    """Binding one session must not inspect another session's message table."""
    from sqlalchemy import inspect as sa_inspect

    import openjiuwen.agent_teams.tools.database.engine as engine_module

    other_table = "team_message_other_session"
    async with file_db.engine.begin() as conn:
        await conn.execute(text(f'CREATE TABLE "{other_table}" (message_id TEXT PRIMARY KEY)'))

    token = set_session_id("message_migration_current")
    try:
        observed: list[str] = []

        class InspectorSpy:
            def __init__(self, connection):
                self._inspector = sa_inspect(connection)

            def __getattr__(self, name):
                return getattr(self._inspector, name)

            def get_columns(self, table_name, *args, **kwargs):
                observed.append(table_name)
                return self._inspector.get_columns(table_name, *args, **kwargs)

        monkeypatch.setattr(engine_module, "inspect", InspectorSpy)
        assert await file_db.create_cur_session_tables()
        current_table = next(
            name for name in engine_module._current_session_migration_tables()
            if name.startswith("team_message_")
        )
        assert current_table in observed
        assert other_table not in observed
    finally:
        reset_session_id(token)


@pytest.mark.asyncio
@pytest.mark.level0
async def test_current_session_legacy_message_columns_are_backfilled(file_db: TeamDatabase) -> None:
    """Legacy protocol/meta columns are still migrated for their own session."""
    from sqlalchemy import inspect

    import openjiuwen.agent_teams.tools.database.engine as engine_module

    token = set_session_id("legacy_message_current")
    try:
        assert await file_db.create_cur_session_tables()
        table_name = next(
            name for name in engine_module._current_session_migration_tables()
            if name.startswith("team_message_")
        )
        async with file_db.engine.begin() as conn:
            await conn.execute(text(f'ALTER TABLE "{table_name}" DROP COLUMN protocol'))
            await conn.execute(text(f'ALTER TABLE "{table_name}" DROP COLUMN meta'))

        assert await file_db.create_cur_session_tables()
        async with file_db.read_session_local() as session:
            conn = await session.connection()
            columns = await conn.run_sync(
                lambda sync_conn: {column["name"] for column in inspect(sync_conn).get_columns(table_name)}
            )
        assert {"protocol", "meta"}.issubset(columns)
    finally:
        reset_session_id(token)


@pytest.mark.asyncio
@pytest.mark.level0
async def test_message_migration_skips_table_disappearing_during_column_probe(
    file_db: TeamDatabase,
    monkeypatch,
) -> None:
    """A concurrent DROP between has_table and get_columns is tolerated."""
    from sqlalchemy import inspect as sa_inspect
    from sqlalchemy.exc import NoSuchTableError

    import openjiuwen.agent_teams.tools.database.engine as engine_module

    token = set_session_id("message_migration_disappears")
    real_inspect = engine_module.inspect
    try:
        class InspectorRace:
            def __init__(self, connection):
                self._inspector = sa_inspect(connection)

            def __getattr__(self, name):
                return getattr(self._inspector, name)

            def get_columns(self, table_name, *args, **kwargs):
                current_table = next(
                    name for name in engine_module._current_session_migration_tables()
                    if name.startswith("team_message_")
                )
                if table_name == current_table:
                    raise NoSuchTableError(table_name)
                return self._inspector.get_columns(table_name, *args, **kwargs)

        monkeypatch.setattr(engine_module, "inspect", InspectorRace)
        assert await file_db.create_cur_session_tables()
    finally:
        monkeypatch.setattr(engine_module, "inspect", real_inspect)
        reset_session_id(token)


@pytest.mark.asyncio
@pytest.mark.level0
async def test_create_cur_session_tables_returns_false_after_retry_exhaustion(
    file_db: TeamDatabase,
    monkeypatch,
) -> None:
    """Exhausted transient DDL retries are visible to the session binder."""
    import openjiuwen.agent_teams.tools.database.engine as engine_module

    async def _timeout(_session):
        raise TimeoutError("watchdog")

    monkeypatch.setattr(engine_module, "_DB_RETRY_ATTEMPTS", 1)
    monkeypatch.setattr(engine_module, "_ensure_session_tables", _timeout)
    assert await file_db.create_cur_session_tables() is False


@pytest.mark.asyncio
@pytest.mark.level0
async def test_create_cur_session_tables_retries_on_watchdog_timeout(file_db: TeamDatabase, monkeypatch) -> None:
    """``create_cur_session_tables`` retries a ``TimeoutError`` raised by the
    write-lock watchdog instead of crashing the member on the first hit.

    Spies ``DbSessions.write`` to raise a builtin ``TimeoutError`` once (the
    exact class the ``asyncio.timeout`` watchdog raises) then succeed on the
    next attempt; asserts the retry completed and the session tables exist.
    """
    from contextlib import asynccontextmanager

    from sqlalchemy import inspect

    import openjiuwen.agent_teams.tools.database.engine as engine_module

    real_write = engine_module.DbSessions.write
    attempts = {"n": 0}

    @asynccontextmanager
    async def flaky_write(self):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise TimeoutError("watchdog")
        async with real_write(self) as session:
            yield session

    monkeypatch.setattr(engine_module.DbSessions, "write", flaky_write)
    # Speed up the retry back-off so the test stays fast.
    monkeypatch.setattr(engine_module, "_DB_RETRY_BASE_DELAY", 0.0)

    assert await file_db.create_cur_session_tables()  # must not raise

    assert attempts["n"] == 2
    # The session tables were created on the successful retry.
    from openjiuwen.agent_teams.tools.database.engine import _current_session_migration_tables

    task_table = _current_session_migration_tables()[0]
    async with file_db.read_session_local() as session:
        conn = await session.connection()
        assert await conn.run_sync(lambda sc: inspect(sc).has_table(task_table))


@pytest.mark.level0
def test_refresh_status_in_session_for_update_carries_order_by():
    """Multi-row ``SELECT ... FOR UPDATE`` in ``_refresh_status_in_session``
    carries ``ORDER BY task_id`` so two concurrent callers with overlapping
    but differently-ordered task_ids acquire row locks in the same order and
    cannot deadlock (issue #115 review round 15).

    On SQLite ``FOR UPDATE`` is stripped (the process-level write lock is the
    serialiser), so this test compiles the query and asserts the ``ORDER BY``
    clause is present rather than exercising a real cross-process deadlock.
    The companion ``_apply_new_edges`` upstream-endpoint FOR UPDATE carries
    the same ordering clause.
    """
    from sqlalchemy import select

    from openjiuwen.agent_teams.tools.models import _get_task_model

    team_task_model = _get_task_model()

    stmt = (
        select(team_task_model.task_id, team_task_model.status)
        .where(team_task_model.task_id.in_(["t1", "t2"]))
        .order_by(team_task_model.task_id)
        .with_for_update()
    )
    compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
    assert "ORDER BY" in compiled.upper(), (
        f"FOR UPDATE query must carry ORDER BY for deterministic lock order; "
        f"compiled: {compiled}"
    )


@pytest.mark.asyncio
@pytest.mark.level1
async def test_retry_on_transient_retries_deadlock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Server-backend deadlock errors are transient and retried.

    ``_apply_new_edges``'s endpoint FOR UPDATE can deadlock with a
    concurrent ``_terminate_task_in_session`` (issue #115 review round 16):
    when the endpoint set contains both an upstream ``X`` and an existing
    downstream of ``X``, the two lock orders can be opposite and the server
    backend aborts the victim. PostgreSQL raises ``"deadlock detected"`` and
    MySQL raises ``"Deadlock found when trying to get lock"``; both must be
    retried because backing off lets the survivor commit and free its locks.
    """
    import openjiuwen.agent_teams.tools.database.engine as engine_module

    monkeypatch.setattr(engine_module, "_DB_RETRY_BASE_DELAY", 0.0)

    for msg in (
        "deadlock detected",
        "Deadlock found when trying to get lock",
        "canceling statement due to deadlock",
    ):
        calls = 0

        async def op() -> str:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OperationalError("UPDATE team_task ...", {}, Exception(msg))
            return "ready"

        assert await retry_on_transient(op, label="test_op") == "ready"
        assert calls == 2, f"deadlock message {msg!r} must be retried, not raised"


@pytest.mark.asyncio
@pytest.mark.level1
async def test_mutate_dependency_graph_retries_on_deadlock(file_db: TeamDatabase, monkeypatch: pytest.MonkeyPatch) -> None:
    """``mutate_dependency_graph`` wraps its write transaction in
    ``retry_on_transient`` so a server-backend deadlock aborts the victim
    and the retried mutation succeeds.

    Simulates the deadlock that ``_apply_new_edges``'s endpoint FOR UPDATE
    can hit against a concurrent ``_terminate_task_in_session``: the first
    ``write()`` checkout raises ``OperationalError("deadlock detected")``,
    the retry proceeds normally. ``_DB_RETRY_BASE_DELAY`` is zeroed so the
    test does not sleep.
    """
    import openjiuwen.agent_teams.tools.database.engine as engine_module

    monkeypatch.setattr(engine_module, "_DB_RETRY_BASE_DELAY", 0.0)

    db = file_db
    await db.team.create_team(team_name="t_dl", display_name="DL", leader_member_name="leader")
    await db.task.create_task("A", "t_dl", "A", "c", "pending")
    await db.task.create_task("B", "t_dl", "B", "c", "pending")

    real_write = db.sessions.write
    attempts = {"n": 0}

    @contextlib.asynccontextmanager
    async def flaky_write(*args, **kwargs):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise OperationalError("UPDATE team_task ...", {}, Exception("deadlock detected"))
        async with real_write(*args, **kwargs) as session:
            yield session

    monkeypatch.setattr(db.sessions, "write", flaky_write)

    result = await db.task.mutate_dependency_graph(team_name="t_dl", add_edges=[("B", "A")])

    assert attempts["n"] == 2, "the deadlock must be retried, not surfaced"
    assert result.ok is True, result.reason
    deps = await db.task.get_task_dependencies("B")
    assert len(deps) == 1
    assert deps[0].depends_on_task_id == "A"


@pytest.mark.asyncio
@pytest.mark.level1
async def test_mutate_dependency_graph_retries_on_deadlock_inside_op(
    file_db: TeamDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deadlock raised *inside* the op's try block (e.g. at ``commit()``)
    must escape the op's catch-all and reach ``retry_on_transient``.

    Regression: the op's ``except Exception`` used to swallow the deadlock
    ``OperationalError`` and return ``GraphMutationResult.fail(...)``, so
    ``retry_on_transient`` saw a normal fail return and never retried — the
    ``except OperationalError`` re-raise fix is what lets the retry fire
    (issue #115 review round 17).
    """
    import openjiuwen.agent_teams.tools.database.engine as engine_module

    monkeypatch.setattr(engine_module, "_DB_RETRY_BASE_DELAY", 0.0)

    db = file_db
    await db.team.create_team(team_name="t_dl_inop", display_name="DL", leader_member_name="leader")
    await db.task.create_task("A", "t_dl_inop", "A", "c", "pending")
    await db.task.create_task("B", "t_dl_inop", "B", "c", "pending")

    real_write = db.sessions.write
    attempts = {"n": 0}

    @contextlib.asynccontextmanager
    async def flaky_write(*args, **kwargs):
        attempts["n"] += 1
        async with real_write(*args, **kwargs) as session:
            if attempts["n"] == 1:
                # Raise the deadlock at commit() — INSIDE _op's try block, so
                # the old ``except Exception`` catch-all swallowed it and
                # returned fail; retry_on_transient never saw the exception.
                async def flaky_commit():
                    raise OperationalError("COMMIT", {}, Exception("deadlock detected"))

                session.commit = flaky_commit
            yield session

    monkeypatch.setattr(db.sessions, "write", flaky_write)

    result = await db.task.mutate_dependency_graph(team_name="t_dl_inop", add_edges=[("B", "A")])

    assert attempts["n"] == 2, "the in-op deadlock must be retried, not swallowed as a fail"
    assert result.ok is True, result.reason
    deps = await db.task.get_task_dependencies("B")
    assert len(deps) == 1
    assert deps[0].depends_on_task_id == "A"


@pytest.mark.asyncio
@pytest.mark.level1
async def test_complete_task_retries_on_deadlock(
    file_db: TeamDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``complete_task`` wraps its write transaction in ``retry_on_transient``
    so a deadlock between ``_terminate_task_in_session`` and a concurrent
    ``mutate_dependency_graph`` / ``_apply_new_edges`` is retried instead of
    bubbling. ``_terminate_task_in_session`` is CAS-guarded, so a retry that
    follows a rolled-back attempt still matches the predecessor status and
    completes cleanly (issue #115 review round 17).
    """
    import openjiuwen.agent_teams.tools.database.engine as engine_module

    monkeypatch.setattr(engine_module, "_DB_RETRY_BASE_DELAY", 0.0)

    db = file_db
    await db.team.create_team(team_name="t_dl_comp", display_name="DL", leader_member_name="leader")
    await db.task.create_task("A", "t_dl_comp", "A", "c", "pending")
    await db.task.update_task_status("A", TaskStatus.IN_PROGRESS.value)

    real_write = db.sessions.write
    attempts = {"n": 0}

    @contextlib.asynccontextmanager
    async def flaky_write(*args, **kwargs):
        attempts["n"] += 1
        async with real_write(*args, **kwargs) as session:
            if attempts["n"] == 1:
                async def flaky_commit():
                    raise OperationalError("COMMIT", {}, Exception("deadlock detected"))

                session.commit = flaky_commit
            yield session

    monkeypatch.setattr(db.sessions, "write", flaky_write)

    result = await db.task.complete_task("A")

    assert attempts["n"] == 2, "the deadlock must be retried, not bubbled"
    assert result is not None, "complete_task should succeed after retry"
    task = result["task"]
    assert task.status == TaskStatus.COMPLETED.value
