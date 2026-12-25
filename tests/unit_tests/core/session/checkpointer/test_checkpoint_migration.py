# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from contextlib import closing
import pickle
import sqlite3

import pytest

from openjiuwen.core.graph.store import GraphState
from openjiuwen.core.session.checkpointer.jsonl import JsonlCheckpointer, JsonlCheckpointerOptions
from openjiuwen.core.session.checkpointer.jsonl.codec import build_envelope, encode_line
from openjiuwen.core.session.checkpointer.jsonl.lock import SessionFileLock
from openjiuwen.core.session.checkpointer.jsonl.path_security import resolve_session_files
from openjiuwen.core.session.checkpointer.migration import (
    MigrationConflict,
    publish_jsonl_snapshot,
    read_jsonl_target,
    read_legacy_sqlite,
    stage_jsonl_snapshot,
)
from openjiuwen.core.session.checkpointer.persistence import PersistenceCheckpointer
from openjiuwen.core.session.checkpointer.step_storage import AgentStepStorage
from tests.unit_tests.core.session.checkpointer.test_persistence_step_checkpoint import make_session
from tests.unit_tests.core.session.checkpointer.test_persistence_storage import MockKVStore
from tests.unit_tests.core.session.checkpointer.test_step_storage import contents, set_msgs


def _commit_rows(conn, rows):
    conn.execute("CREATE TABLE IF NOT EXISTS kv_store (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.executemany("INSERT INTO kv_store VALUES (?, ?)", rows.items())
    conn.commit()


async def _legacy_fixture(sid, *, blob, steps):
    store = MockKVStore()
    checkpoint = PersistenceCheckpointer(store)
    session = make_session(sid, "agent:one")
    if blob:
        set_msgs(session, ["old blob"])
        await checkpoint.post_agent_execute(session)
    if steps:
        set_msgs(session, ["first step"])
        await checkpoint._step_storage.append(session, kind="step", iteration=0, query="q")
        set_msgs(session, ["first step", "last step"])
        await checkpoint._step_storage.append(session, kind="final", iteration=1, query="q")
    return store._store


@pytest.mark.asyncio
@pytest.mark.parametrize("blob,steps", [(True, False), (True, True), (False, True)])
async def test_legacy_blob_and_step_tracks_round_trip(tmp_path, blob, steps):
    sid = "session_1"
    source = tmp_path / "checkpoint.db"
    rows = await _legacy_fixture(sid, blob=blob, steps=steps)
    with closing(sqlite3.connect(source)) as conn:
        _commit_rows(conn, rows)

    sessions, _ = read_legacy_sqlite(source)
    legacy = sessions[sid]
    paths = resolve_session_files(tmp_path, sid)
    with SessionFileLock(paths.lock, sid):
        target = read_jsonl_target(paths)
        with stage_jsonl_snapshot(target, legacy.entities()) as (staged, fingerprint):
            publish_jsonl_snapshot(target, staged, tmp_path / "backup")
            with pytest.raises(MigrationConflict, match="changed before"):
                publish_jsonl_snapshot(target, staged, tmp_path / "backup")
        target = read_jsonl_target(paths)
        assert target.next_seq == 1
        assert target.fingerprint == fingerprint
        assert target.entities == legacy.entities()

    cp = JsonlCheckpointer(JsonlCheckpointerOptions(root=tmp_path))
    try:
        session = make_session(sid, "agent:one")
        await cp.pre_agent_execute(session, None)
        assert contents(session) == (["first step", "last step"] if steps else ["old blob"])
    finally:
        await cp.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("tail", ["corrupt", "gap"])
async def test_legacy_corrupt_or_missing_step_never_uses_blob_or_mutates_source(tmp_path, tail):
    sid = "session_1"
    source = tmp_path / "checkpoint.db"
    rows = await _legacy_fixture(sid, blob=True, steps=True)
    key = AgentStepStorage._key(sid, "agent:one", 1)
    if tail == "corrupt":
        rows[key] = b"broken pickle"
    else:
        rows.pop(AgentStepStorage._key(sid, "agent:one", 0))
    with closing(sqlite3.connect(source)) as conn:
        _commit_rows(conn, rows)
    before = source.read_bytes()
    sessions, _ = read_legacy_sqlite(source)
    with pytest.raises((MigrationConflict, pickle.UnpicklingError)):
        sessions[sid].entities()
    assert source.read_bytes() == before


@pytest.mark.asyncio
async def test_read_unmerged_wal_and_special_session_id_without_touching_sidecars(tmp_path):
    sid = "old:子会话; #%?"
    source = tmp_path / "checkpoint.db"
    rows = await _legacy_fixture(sid, blob=True, steps=False)
    with closing(sqlite3.connect(source)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        _commit_rows(conn, rows)
        before = {path.name: path.read_bytes() for path in tmp_path.glob("checkpoint.db*")}
        assert len(before["checkpoint.db"]) == 4096
        assert before["checkpoint.db-wal"]
        sessions, _ = read_legacy_sqlite(source)
        assert set(sessions) == {sid}
        assert ("agent", "agent:one") in sessions[sid].entities()
        assert {path.name: path.read_bytes() for path in tmp_path.glob("checkpoint.db*")} == before
        with pytest.raises(ValueError, match="invalid session_id"):
            resolve_session_files(tmp_path, sid)


@pytest.mark.asyncio
async def test_multi_entity_snapshot_checks_crc_and_replays_all_namespaces(tmp_path):
    sid = "multi"
    source = tmp_path / "checkpoint.db"
    rows = await _legacy_fixture(sid, blob=True, steps=False)
    for ns, name, suffix, value in [
        ("agent-team", "team", "agent_team_state_blobs", {"team": 7}),
        ("workflow", "flow", "workflow_state_blobs", {"state": 1}),
        ("workflow", "flow", "workflow_update_blobs", {"updates": 2}),
    ]:
        rows[f"{sid}:{ns}:{name}:{suffix}_dump_type"] = "pickle"
        rows[f"{sid}:{ns}:{name}:{suffix}"] = pickle.dumps(value)
    rows[f"{sid}:workflow-graph:flow:checkpoint_data_type"] = "pickle"
    rows[f"{sid}:workflow-graph:flow:checkpoint_data_value"] = pickle.dumps(
        GraphState("flow", 9, {}, [], {}, {})
    )
    with closing(sqlite3.connect(source)) as conn:
        _commit_rows(conn, rows)
    legacy = read_legacy_sqlite(source)[0][sid]
    paths = resolve_session_files(tmp_path, sid)
    with SessionFileLock(paths.lock, sid):
        entities = legacy.entities()
        assert len(entities) == 4
        target = read_jsonl_target(paths)
        with stage_jsonl_snapshot(target, entities) as (staged, _):
            publish_jsonl_snapshot(target, staged, tmp_path / "backup")
        assert read_jsonl_target(paths).entities == entities
        corrupted = paths.active.read_bytes().replace(b'"seq":0', b'"seq":9')
        paths.active.write_bytes(corrupted)
        with pytest.raises(MigrationConflict, match="corrupt"):
            read_jsonl_target(paths)
        assert paths.active.read_bytes() == corrupted


@pytest.mark.asyncio
async def test_read_complete_rotation_chain_without_repair(tmp_path):
    sid = "rotated"
    cp = JsonlCheckpointer(JsonlCheckpointerOptions(root=tmp_path, max_segment_events=1))
    try:
        session = make_session(sid)
        set_msgs(session, ["first"])
        await cp.post_agent_execute(session)
        set_msgs(session, ["first", "second"])
        await cp.post_agent_execute(session)
    finally:
        await cp.close()
    paths = resolve_session_files(tmp_path, sid)
    archives = paths.list_archives()
    assert len(archives) == 1
    with SessionFileLock(paths.lock, sid):
        assert read_jsonl_target(paths).append_only
        archives[0].unlink()
        assert not read_jsonl_target(paths).append_only


def test_explicit_active_snapshot_metadata_blocks_idle_inference(tmp_path):
    paths = resolve_session_files(tmp_path, "active")
    frame = build_envelope(1, 1.0, "session", "*", "snapshot", {"entities": [{
        "ns": "agent",
        "entity_id": "agent-1",
        "snapshot": {"context": {}, "state": {}},
        "track_meta": {"status": "active", "last_kind": "final", "last_iteration": 0, "last_query": "q"},
    }]})
    paths.active.write_bytes(encode_line(frame))
    with SessionFileLock(paths.lock, paths.session_id):
        result = read_jsonl_target(paths)
    assert result.entities["agent", "agent-1"].status == "active"
