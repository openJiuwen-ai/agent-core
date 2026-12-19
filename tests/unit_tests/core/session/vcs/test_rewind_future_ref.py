# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Rewind/restore must refuse refs and WAL states that are not in this session's history."""

import pytest

from openjiuwen.core.session.vcs.jsonl_backend import JsonlBackend
from openjiuwen.core.session.vcs.manager import VersioningManager
from openjiuwen.core.session.vcs.models import Commit, Head, LogEntry, StateDelta


@pytest.mark.asyncio
async def test_rewind_future_event_ref_is_rejected(tmp_path) -> None:
    async def provider() -> dict:
        return {"context": {}, "state": {}}

    async def applier(_snapshot: dict) -> None:
        return None

    backend = JsonlBackend("s1", tmp_path)
    manager = VersioningManager(
        "s1",
        backend,
        snapshot_provider=provider,
        applier=applier,
    )

    with pytest.raises(Exception, match="unknown vcs ref"):
        await manager.rewind("e5")

    assert manager.current_head().event_id == 0


def _entry(event_id: int) -> LogEntry:
    return LogEntry(event_id=event_id, state=StateDelta(set={"k": event_id}), ts=1.0)


@pytest.mark.asyncio
async def test_restore_refuses_on_wal_hole(tmp_path) -> None:
    """A corrupt record in the MIDDLE of the WAL leaves a hole after the
    jsonl read skips it. Replaying deltas past their missing predecessors
    would silently build an inconsistent state, so restore refuses with the
    same explicitness as the unknown-ref rejection."""
    async def provider() -> dict:
        return {"context": {}, "state": {}}

    async def applier(_snapshot: dict) -> None:
        return None

    backend = JsonlBackend("s1", tmp_path)
    manager = VersioningManager("s1", backend, snapshot_provider=provider, applier=applier)
    await backend.append_log(_entry(1))
    await backend.append_log(_entry(2))
    # Corrupt the middle: event 3's record is damaged, event 4 stays valid.
    log_path = tmp_path / "s1" / "logs" / "log.jsonl"
    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write('{"event_id": 3, "ts": 1.0, "crc": 99999, ')
    await backend.append_log(_entry(4))
    await backend.put_head(Head(event_id=4))

    with pytest.raises(Exception, match="hole at event_id 3"):
        await manager.restore("e4")


@pytest.mark.asyncio
async def test_rewind_repairs_wal_hole(tmp_path) -> None:
    """rewind stays usable while a hole blocks every other entry: it falls
    back to the last continuous event before the hole, truncates the hole
    away, and the session keeps appending normally afterwards."""
    async def provider() -> dict:
        return {"context": {}, "state": dict(live["state"])}

    async def applier(snapshot: dict) -> None:
        live["state"] = dict(snapshot["state"])

    live: dict = {"context": {}, "state": {}}
    backend = JsonlBackend("s1", tmp_path)
    manager = VersioningManager("s1", backend, snapshot_provider=provider, applier=applier)
    await backend.append_log(_entry(1))
    await backend.append_log(_entry(2))
    log_path = tmp_path / "s1" / "logs" / "log.jsonl"
    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write('{"event_id": 3, "ts": 1.0, "crc": 99999, ')
    await backend.append_log(_entry(4))
    await backend.put_head(Head(event_id=4))

    restored = await manager.rewind("e4")

    assert restored["state"] == {"k": 2}
    assert manager.current_head().event_id == 2
    assert live["state"] == {"k": 2}
    # the hole and everything after it are physically gone
    assert [e.event_id for e in await backend.read_log()] == [1, 2]

    # mutating entries work again, with event ids continuing cleanly
    live["state"]["k"] = 3
    ref = await manager.append()
    assert ref == "e3"
    assert (await manager.restore("e3"))["state"] == {"k": 3}


@pytest.mark.asyncio
async def test_replay_tolerates_duplicate_event_id(tmp_path) -> None:
    """A crash between append_log and put_head makes the next append reuse
    the same event_id, so the WAL can hold two records with one id. Replay
    keeps the first record (first-wins) instead of refusing with a bogus
    hole; append keeps working."""
    async def provider() -> dict:
        return {"context": {}, "state": {}}

    async def applier(_snapshot: dict) -> None:
        return None

    backend = JsonlBackend("s1", tmp_path)
    manager = VersioningManager("s1", backend, snapshot_provider=provider, applier=applier)
    await backend.append_log(_entry(1))
    await backend.append_log(_entry(2))
    # the crash-window duplicate: same id, different content
    await backend.append_log(
        LogEntry(event_id=2, state=StateDelta(set={"k": "dup"}), ts=1.0)
    )
    await backend.put_head(Head(event_id=2))

    restored = await manager.restore("e2")

    assert restored["state"] == {"k": 2}
    # mutating entries are not blocked by the duplicate id
    ref = await manager.append()
    assert ref == "e3"


@pytest.mark.asyncio
async def test_restore_succeeds_with_torn_tail(tmp_path) -> None:
    """A torn trailing line produces no hole (nothing valid follows it), so
    crash recovery keeps working: restore replays the readable prefix."""
    async def provider() -> dict:
        return {"context": {}, "state": {}}

    async def applier(_snapshot: dict) -> None:
        return None

    backend = JsonlBackend("s1", tmp_path)
    manager = VersioningManager("s1", backend, snapshot_provider=provider, applier=applier)
    await backend.append_log(_entry(1))
    await backend.append_log(_entry(2))
    await backend.put_head(Head(event_id=2))
    log_path = tmp_path / "s1" / "logs" / "log.jsonl"
    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write('{"event_id": 3, "ts": 1.0, "crc": 99999, ')

    restored = await manager.restore("e2")

    assert restored["state"] == {"k": 2}


@pytest.mark.asyncio
async def test_torn_tail_with_advanced_head_rolls_head_back(tmp_path) -> None:
    """A crash between the HEAD fsync and the log write (torn tail under
    FSYNC_BATCH) leaves the persisted head ahead of the real log tail.
    Startup must roll the head back to the last continuous event: the next
    append then continues cleanly instead of writing over a gap that would
    surface as a permanent hole on the next restart. No valid log line is
    touched."""
    async def provider() -> dict:
        return {"context": {}, "state": dict(live["state"])}

    async def applier(snapshot: dict) -> None:
        live["state"] = dict(snapshot["state"])

    live: dict = {"context": {}, "state": {}}
    backend = JsonlBackend("s1", tmp_path)
    manager = VersioningManager("s1", backend, snapshot_provider=provider, applier=applier)
    await backend.append_log(_entry(1))
    await backend.append_log(_entry(2))
    await backend.append_log(_entry(3))
    # crash window: head fsynced for event 4, but event 4's log line never
    # reached the disk
    await backend.put_head(Head(event_id=4))

    # startup rolls the head back to the log tail, then the next append
    # reuses event 4 instead of jumping to 5 over a hole
    fresh = VersioningManager("s1", backend, snapshot_provider=provider, applier=applier)
    live["state"]["k"] = 4
    ref = await fresh.append()
    assert ref == "e4"
    assert fresh.current_head().event_id == 4

    # a fresh restart replays continuously: no hole was opened
    fresh2 = VersioningManager("s1", backend, snapshot_provider=provider, applier=applier)
    assert (await fresh2.restore("e4"))["state"] == {"k": 4}
    assert [e.event_id for e in await backend.read_log()] == [1, 2, 3, 4]


@pytest.mark.asyncio
async def test_restore_refuses_commit_past_log_tail(tmp_path) -> None:
    """A stale commit record can point past the real log tail (its event_id
    survives the torn-tail head rollback). Restoring it must refuse instead
    of returning the state of an earlier event as if it were the commit's."""
    async def provider() -> dict:
        return {"context": {}, "state": {}}

    async def applier(_snapshot: dict) -> None:
        return None

    backend = JsonlBackend("s1", tmp_path)
    manager = VersioningManager("s1", backend, snapshot_provider=provider, applier=applier)
    await backend.append_log(_entry(1))
    await backend.append_log(_entry(2))
    await backend.append_log(_entry(3))
    await backend.put_head(Head(event_id=4))
    await backend.put_commit(Commit(
        commit_id="c4", parent_id=None, event_id_high=4, message="", ts=1.0,
    ))

    with pytest.raises(Exception, match="ends at event_id 3"):
        await manager.restore("c4")
    # the head rollback is persisted: the next append reuses event 4
    assert (await manager.append()) == "e4"


@pytest.mark.asyncio
async def test_rewind_refuses_commit_past_log_tail(tmp_path) -> None:
    """rewind to a stale commit pointing past the log tail must refuse with
    the same explicitness as restore instead of silently landing on an
    earlier event."""
    async def provider() -> dict:
        return {"context": {}, "state": {}}

    async def applier(_snapshot: dict) -> None:
        return None

    backend = JsonlBackend("s1", tmp_path)
    manager = VersioningManager("s1", backend, snapshot_provider=provider, applier=applier)
    await backend.append_log(_entry(1))
    await backend.append_log(_entry(2))
    await backend.append_log(_entry(3))
    await backend.put_head(Head(event_id=4))
    await backend.put_commit(Commit(
        commit_id="c4", parent_id=None, event_id_high=4, message="", ts=1.0,
    ))

    with pytest.raises(Exception, match="ends at event_id 3"):
        await manager.rewind("c4")
