# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Offline SQLite checkpoint reading and JSONL snapshot publication.

Both formats can contain pickled state. Use only with the same trusted storage
directories as the normal checkpointer providers.
"""

import base64
import hashlib
import os
import shutil
import sqlite3
import time
from collections import defaultdict
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from itertools import chain
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

from openjiuwen.core.foundation.store.kv.db_based_kv_store import DbBasedKVStore
from openjiuwen.core.graph.store import GraphState, create_serializer
from openjiuwen.core.session.checkpointer.base import (
    SESSION_NAMESPACE_AGENT,
    SESSION_NAMESPACE_AGENT_TEAM,
    SESSION_NAMESPACE_WORKFLOW,
    WORKFLOW_NAMESPACE_GRAPH,
)
from openjiuwen.core.session.checkpointer.jsonl.checkpointer import (
    OP_CLEAR,
    OP_SNAPSHOT,
    OP_UPSERT,
    _Entity as CheckpointEntity,
    _STEP_OPS,
    _build_snapshot,
    _replay,
    _replay_record,
    _set_track,
)
from openjiuwen.core.session.checkpointer.jsonl.codec import (
    JsonlEnvelope,
    build_envelope,
    decode_line,
    encode_line,
)
from openjiuwen.core.session.checkpointer.jsonl.engine import _fsync_dir
from openjiuwen.core.session.checkpointer.jsonl.path_security import SessionFilePaths
from openjiuwen.core.session.checkpointer.jsonl.serde import from_json_safe, to_json_safe
from openjiuwen.core.session.checkpointer.persistence import (
    AgentStorage,
    AgentTeamStorage,
    GraphStore,
    WorkflowStorage,
)
from openjiuwen.core.session.checkpointer.step_delta import (
    RangeDelta,
    StepRecord,
    build_step_snapshot,
)
from openjiuwen.core.session.checkpointer.step_storage import (
    SESSION_NAMESPACE_AGENT_STEP,
    AgentStepStorage,
)
from openjiuwen.core.session.vcs.codec import decode_message
from openjiuwen.core.session.vcs.models import MessageDelta, StateDelta

_STATE_PAIRS = {
    SESSION_NAMESPACE_AGENT: AgentStorage.STATE_KEY_PAIRS,
    SESSION_NAMESPACE_AGENT_TEAM: AgentTeamStorage.STATE_KEY_PAIRS,
    SESSION_NAMESPACE_WORKFLOW: WorkflowStorage.STATE_KEY_PAIRS,
    WORKFLOW_NAMESPACE_GRAPH: GraphStore.STATE_KEY_PAIRS,
}
_SUFFIX_NAMESPACES = {suffix: ns for ns, pairs in _STATE_PAIRS.items() for suffix in chain.from_iterable(pairs)}
_SERDE = create_serializer("pickle")
EntityTable = dict[tuple[str, str], CheckpointEntity]


class MigrationConflict(ValueError):
    """State cannot be migrated without making an unsafe assumption."""


@dataclass
class LegacySession:
    session_id: str
    fingerprint: str
    rows: dict[tuple[str, str], dict[str, str | bytes]]
    ambiguous: bool = False

    def entities(self) -> EntityTable:
        """Decode one session, preferring the complete step track to a blob."""
        if self.ambiguous:
            raise MigrationConflict("ambiguous legacy checkpoint namespace in key")
        entities = {}
        for (ns, entity_id), values in self.rows.items():
            if ns == SESSION_NAMESPACE_AGENT_STEP:
                entities[SESSION_NAMESPACE_AGENT, entity_id] = _step_entity(values)
                continue
            if ns == SESSION_NAMESPACE_AGENT and (SESSION_NAMESPACE_AGENT_STEP, entity_id) in self.rows:
                continue
            states = [_load_pair(values, pair) for pair in _STATE_PAIRS[ns]]
            raw = states[0]
            if ns == SESSION_NAMESPACE_AGENT:
                if not isinstance(raw, dict):
                    raise MigrationConflict("invalid agent state blob")
                entity = CheckpointEntity(snapshot=build_step_snapshot(raw), status="idle")
                _validate_contexts(entity.snapshot["context"])
            elif ns == SESSION_NAMESPACE_WORKFLOW:
                if any(state is not None and not isinstance(state, dict) for state in states):
                    raise MigrationConflict("invalid workflow state or updates")
                entity = CheckpointEntity(snapshot=to_json_safe({"state": raw, "updates": states[1]}))
            else:
                expected_type = GraphState if ns == WORKFLOW_NAMESPACE_GRAPH else dict
                if not isinstance(raw, expected_type):
                    raise MigrationConflict(f"invalid {ns} state blob")
                entity = CheckpointEntity(snapshot=to_json_safe(raw))
            entities[ns, entity_id] = entity
        return entities


def _load_pair(values: dict, pair: tuple[str, str]):
    type_key, blob_key = pair
    if type_key not in values and blob_key not in values:
        return None  # Workflow state and updates can be saved independently.
    if type_key not in values or blob_key not in values:
        raise MigrationConflict("incomplete legacy state blob and dump type pair")
    dump_type = values[type_key]
    if isinstance(dump_type, bytes):
        dump_type = dump_type.decode("utf-8")
    if dump_type != "pickle":
        raise MigrationConflict("unsupported legacy state dump type")
    blob = _kv_bytes(values[blob_key])
    return _SERDE.loads_typed((dump_type, blob))


def _kv_bytes(value: str | bytes) -> bytes:
    if isinstance(value, bytes):
        return value
    prefix = DbBasedKVStore.BYTES_PREFIX
    return base64.b64decode(value.removeprefix(prefix), validate=True)


def _load_step(value: str | bytes, index: int) -> StepRecord:
    record = _SERDE.loads_typed(("pickle", _kv_bytes(value)))
    if not isinstance(record, StepRecord) or record.seq != index or record.kind not in _STEP_OPS:
        raise MigrationConflict(f"invalid legacy step at {index}")
    if not isinstance(record.iteration, int) or not isinstance(record.query, str):
        raise MigrationConflict(f"invalid metadata at legacy step {index}")
    if not isinstance(record.state, StateDelta):
        raise MigrationConflict(f"invalid state delta at legacy step {index}")
    if record.state_full is not None and not isinstance(record.state_full, dict):
        raise MigrationConflict(f"invalid full state at legacy step {index}")
    if not isinstance(record.context, list):
        raise MigrationConflict(f"invalid context deltas at legacy step {index}")
    return record


def _step_entity(values: dict[str, str | bytes]) -> CheckpointEntity:
    records = []
    context_lengths: dict[str, int] = {}
    for index, (suffix, value) in enumerate(sorted(values.items())):
        if AgentStepStorage.sequence_of(suffix) != index:
            raise MigrationConflict(f"legacy step sequence gap or invalid key at {index}")
        record = _load_step(value, index)
        for delta in record.context:
            _validate_delta(delta, context_lengths)
        records.append((index, record))

    context, state = AgentStepStorage.replay(records)
    _validate_contexts(context)
    last = records[-1][1]
    entity = CheckpointEntity(snapshot={"context": context, "state": state})
    _set_track(entity, last.kind, last.iteration, last.query)
    return entity


def _validate_delta(delta: MessageDelta | RangeDelta, lengths: dict[str, int]) -> None:
    if not isinstance(delta, (MessageDelta, RangeDelta)) or not isinstance(delta.messages, list):
        raise MigrationConflict("invalid context delta")
    cid = delta.context_id
    size = lengths.get(cid, 0)
    _validate_contexts({cid: {"messages": delta.messages, "offload_messages": delta.offload_messages}})
    if isinstance(delta, RangeDelta):
        if not 0 <= delta.start <= delta.end <= size:
            raise MigrationConflict("invalid context replacement range")
        size -= delta.end - delta.start
    elif delta.kind == "reset":
        size = 0
    elif delta.kind != "append":
        raise MigrationConflict("invalid context delta kind")
    lengths[cid] = size + len(delta.messages)


def _validate_contexts(contexts: dict) -> None:
    """Decode every row strictly; runtime's best-effort decoder may drop rows."""
    for context in contexts.values():
        messages = context.get("messages", [])
        if not isinstance(messages, list):
            raise MigrationConflict("invalid checkpoint message list")
        for message in messages:
            decode_message(message)
        for offloaded in (context.get("offload_messages") or {}).values():
            if not isinstance(offloaded, list):
                raise MigrationConflict("invalid checkpoint offload message list")
            for message in offloaded:
                decode_message(message)


def _split_key(key: str) -> list[tuple[str, str, str, str]]:
    """Find the namespace using the storage suffix, without splitting IDs on ':'."""
    prefix, sep, suffix = key.rpartition(":")
    if not sep:
        return []
    namespace = _SUFFIX_NAMESPACES.get(suffix, SESSION_NAMESPACE_AGENT_STEP)
    parts = prefix.split(f":{namespace}:")
    return [
        (f":{namespace}:".join(parts[:i]), namespace, f":{namespace}:".join(parts[i:]), suffix)
        for i in range(1, len(parts))
        if parts[0] and parts[-1]
    ]


def file_fingerprint(path: Path) -> str:
    """Digest a file without asking its storage engine to recover it."""
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _sqlite_stat(path: Path) -> tuple[int, int, int] | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


@contextmanager
def _readonly_connection(path: Path) -> Iterator[tuple[sqlite3.Connection, float]]:
    # SQLite may change read marks in a source -shm even with mode=ro. Copy the
    # stable DB/WAL pair under private temporary storage and let SQLite build
    # its WAL index there. The WAL remains intact and its commits are visible.
    sources = (path, path.with_name(f"{path.name}-wal"))
    with TemporaryDirectory(prefix="checkpoint-sqlite-") as temp:
        copies = [Path(temp) / source.name for source in sources]
        for _ in range(3):
            before = [_sqlite_stat(source) for source in sources]
            if before[0] is None:
                raise FileNotFoundError(path)
            try:
                for source, copy, stat in zip(sources, copies, before):
                    if stat is not None:
                        shutil.copyfile(source, copy)
                    else:
                        copy.unlink(missing_ok=True)
                stable = all(
                    stat is None or file_fingerprint(source) == file_fingerprint(copy)
                    for source, copy, stat in zip(sources, copies, before)
                )
            except FileNotFoundError:
                continue
            if stable and before == [_sqlite_stat(source) for source in sources]:
                break
        else:
            raise MigrationConflict("legacy SQLite DB or WAL changed while being captured")
        with closing(sqlite3.connect(copies[0].as_uri() + "?mode=ro", uri=True)) as conn:
            yield conn, max(stat[2] for stat in before if stat is not None) / 1_000_000_000


def read_legacy_sqlite(path: Path) -> tuple[dict[str, LegacySession], float]:
    """Read committed rows with a per-session content fingerprint and source mtime.

    Only grouping is done here. A malformed value can fail just its own session
    when the caller decodes it, without preventing other sessions from loading.
    """
    sessions = {}
    digests = defaultdict(hashlib.sha256)
    with _readonly_connection(path.resolve()) as (conn, mtime):
        for key, value in conn.execute("SELECT key, value FROM kv_store ORDER BY key"):
            matches = _split_key(key)
            for sid, ns, entity_id, suffix in matches:
                session = sessions.setdefault(sid, LegacySession(sid, "", {}))
                session.ambiguous |= len(matches) != 1
                session.rows.setdefault((ns, entity_id), {})[suffix] = value
                for field in (key, value):
                    raw = field.encode("utf-8") if isinstance(field, str) else field
                    digests[sid].update(len(raw).to_bytes(8, "big") + raw)
    for sid, session in sessions.items():
        session.fingerprint = digests[sid].hexdigest()
    return sessions, mtime


@dataclass(frozen=True)
class JsonlMigrationTarget:
    paths: SessionFilePaths
    entities: EntityTable
    fingerprint: str | None
    next_seq: int
    first_timestamp: float | None
    append_only: bool


def _read_segment(path: Path) -> tuple[list[JsonlEnvelope], str]:
    records = []
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for raw in handle:
            digest.update(raw)
            frame = decode_line(raw)
            if frame is None or (records and frame.seq != records[-1].seq + 1):
                raise MigrationConflict("corrupt or discontinuous JSONL frames")
            records.append(frame)
    if not records or (records[0].seq != 0 and records[0].op != OP_SNAPSHOT):
        raise MigrationConflict("missing JSONL baseline")
    return records, digest.hexdigest()


def _append_only_agent_event(previous: CheckpointEntity | None, frame: JsonlEnvelope) -> bool:
    before = (previous.snapshot or {}).get("context", {}) if previous is not None else {}
    if frame.op == OP_UPSERT:
        after = from_json_safe(frame.payload["snapshot"])["context"]
        return all(
            cid in after
            and ctx["messages"] == after[cid]["messages"][:len(ctx["messages"])]
            and ctx.get("offload_messages") == after[cid].get("offload_messages")
            for cid, ctx in before.items()
        )
    deltas = from_json_safe(frame.payload.get("context") or [])
    lengths = {cid: len(ctx["messages"]) for cid, ctx in before.items()}
    append_only = True
    for delta in deltas:
        _validate_delta(delta, lengths)
        append_only &= (
            isinstance(delta, MessageDelta)
            and (delta.kind == "append" or (delta.kind == "reset" and delta.context_id not in before))
        )
    return append_only


def _check_jsonl_history(segments: Iterator[list[JsonlEnvelope]]) -> tuple[EntityTable, float | None, bool]:
    """Replay each segment and recognize rotations that preserve the previous baseline."""
    append_only = True
    next_seq = 0
    first_ts = None
    entities = {}
    for records in segments:
        head = records[0]
        if first_ts is None:
            first_ts = head.ts
        if head.seq != next_seq or (next_seq > 0 and head.op != OP_SNAPSHOT):
            append_only = False
        for index, frame in enumerate(records):
            if frame.op == OP_SNAPSHOT:
                # Status can change in memory ahead of a write. Compare durable
                # entity payloads rather than the derived runtime status.
                same_baseline = _same_rotation_baseline(entities, frame)
                append_only &= index == 0 and frame.seq > 0 and same_baseline
            elif frame.op == OP_CLEAR:
                append_only = False
            elif frame.ns not in _STATE_PAIRS or frame.op not in (OP_UPSERT, *_STEP_OPS):
                raise MigrationConflict(f"unrecognized JSONL frame at sequence {frame.seq}")
            elif frame.op in _STEP_OPS and frame.ns != SESSION_NAMESPACE_AGENT:
                raise MigrationConflict(f"unexpected step namespace at sequence {frame.seq}")
            elif frame.ns == SESSION_NAMESPACE_AGENT:
                append_only &= _append_only_agent_event(entities.get((frame.ns, frame.entity_id)), frame)
            entities = _replay_record(entities, frame)
            if frame.op == OP_SNAPSHOT:
                for item in frame.payload["entities"]:
                    status = (item.get("track_meta") or {}).get("status")
                    if item["ns"] == SESSION_NAMESPACE_AGENT and status in ("active", "interrupted", "resume_pending"):
                        # Runtime derives its resumable track from last_kind.
                        # Migration must also honor an explicit non-idle marker.
                        entities[item["ns"], item["entity_id"]].status = status
        next_seq = records[-1].seq + 1
    return entities, first_ts, append_only


def _same_rotation_baseline(entities: EntityTable, frame: JsonlEnvelope) -> bool:
    items = frame.payload.get("entities")
    if frame.ns != "session" or frame.entity_id != "*" or not isinstance(items, list):
        raise MigrationConflict("invalid JSONL session snapshot")
    after = {(item["ns"], item["entity_id"]): item["snapshot"] for item in items}
    if len(after) != len(items) or any(ns not in _STATE_PAIRS for ns, _ in after):
        raise MigrationConflict("unrecognized or duplicate JSONL snapshot entity")
    before = {(item["ns"], item["entity_id"]): item["snapshot"] for item in _build_snapshot(entities)["entities"]}
    return before == after


def _target_segments(archives: list[Path], active: list[JsonlEnvelope]) -> Iterator[list[JsonlEnvelope]]:
    for archive in archives:
        yield _read_segment(archive)[0]
    yield active


def read_jsonl_target(paths: SessionFilePaths) -> JsonlMigrationTarget:
    """Replay the JSONL log without repair. Caller holds the session write lock."""
    archives = paths.list_archives()
    if paths.snapshot_tmp.exists():
        raise MigrationConflict("unfinished JSONL rotation")
    if not paths.active.exists():
        if archives:
            raise MigrationConflict("JSONL has only rotated segments")
        return JsonlMigrationTarget(paths, {}, None, 0, None, True)
    if paths.active.stat().st_size == 0:
        if archives:
            raise MigrationConflict("empty JSONL active segment has archives; recovery baseline is uncertain")
        return JsonlMigrationTarget(paths, {}, file_fingerprint(paths.active), 0, None, True)
    records, fingerprint = _read_segment(paths.active)
    entities, first_ts, append_only = _check_jsonl_history(_target_segments(archives, records))
    for (ns, _), entity in entities.items():
        if entity.snapshot is None:
            raise MigrationConflict("JSONL has an entity without a durable snapshot")
        if ns == SESSION_NAMESPACE_AGENT:
            _validate_contexts(entity.snapshot["context"])
        else:
            from_json_safe(entity.snapshot)
    return JsonlMigrationTarget(paths, entities, fingerprint, records[-1].seq + 1, first_ts, append_only)


def has_published_snapshot(paths: SessionFilePaths, fingerprint: str) -> bool:
    """Recognize a published snapshot after normal appends or segment rotation."""
    for path in [paths.active, *paths.list_archives()]:
        if path.exists():
            with path.open("rb") as handle:
                if hashlib.sha256(handle.readline()).hexdigest() == fingerprint:
                    return True
    return False


@contextmanager
def stage_jsonl_snapshot(
    target: JsonlMigrationTarget, entities: EntityTable, *, staging_dir: Path | None = None,
) -> Iterator[tuple[Path, str]]:
    """Write and independently replay a durable temporary snapshot."""
    payload = _build_snapshot(entities)
    frame = build_envelope(target.next_seq, time.time(), "session", "*", OP_SNAPSHOT, payload)
    with NamedTemporaryFile(
        dir=staging_dir or target.paths.root, prefix=".migration-", suffix=".tmp", delete=False,
    ) as handle:
        staged = Path(handle.name)
        try:
            handle.write(encode_line(frame))
            handle.flush()
            os.fsync(handle.fileno())
        except BaseException:
            handle.close()
            staged.unlink(missing_ok=True)
            raise
    try:
        records, fingerprint = _read_segment(staged)
        replayed = _replay(records)
        if replayed.keys() != entities.keys() or _build_snapshot(replayed) != payload:
            raise MigrationConflict("staged JSONL snapshot failed full entity replay validation")
        for (ns, _), entity in replayed.items():
            if ns == SESSION_NAMESPACE_AGENT:
                _validate_contexts(entity.snapshot["context"])
            else:
                from_json_safe(entity.snapshot)
        yield staged, fingerprint
    finally:
        staged.unlink(missing_ok=True)


def publish_jsonl_snapshot(target: JsonlMigrationTarget, staged: Path, backup: Path) -> None:
    """Recheck the active file, preserve its preimage, then atomically publish.

    Caller holds the session write lock throughout read, stage and publish.
    """
    active = target.paths.active
    current = file_fingerprint(active) if active.exists() else None
    if current != target.fingerprint:
        raise MigrationConflict("JSONL changed before snapshot publication")
    if current is not None:
        with backup.open("wb") as handle, active.open("rb") as original:
            shutil.copyfileobj(original, handle)
            handle.flush()
            os.fsync(handle.fileno())
        if file_fingerprint(backup) != current:
            raise MigrationConflict("JSONL backup did not match the target fingerprint")
        _fsync_dir(backup.parent)
        if file_fingerprint(active) != current:
            raise MigrationConflict("JSONL changed while backing up the active segment")
    os.replace(staged, active)
    _fsync_dir(active.parent)
