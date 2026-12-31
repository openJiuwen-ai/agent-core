# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""JSONL event-log checkpointer (``type="jsonl"``).

Every session owns its own append-only JSONL file (``<root>/<session_id>.jsonl``,
see :mod:`engine`). All five storage domains of the :class:`Checkpointer`
contract (``agent``, ``agent-team``, ``workflow``, ``workflow-graph`` and the
``session`` snapshot) share that file; each frame carries ``(ns, entity_id, op)`` and
replaying the frames in order rebuilds one in-memory entity per
``(ns, entity_id)``.

Write rule (per session, serialized by a handle-level ``asyncio.Lock``)::

    ensure_loaded -> should_rotate ? rotate_with_snapshot(pre-write baselines)
                  -> diff -> engine.append (durable) -> advance baseline

The in-memory baseline only advances after ``append`` returned, so a failed
write leaves the old baseline for the next round to cover. The history is never
rewritten: ``post_agent_execute`` merges into the same step track and skips the
write when nothing changed since the last durable baseline.

Recovery reads only the newest valid segment (which starts with a ``snapshot`` frame
after a rotation) and never fabricates events: whatever the last CRC-valid frame
implies is the state that comes back.
"""

import asyncio
import stat
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from openjiuwen.core.common.constants.constant import INTERACTIVE_INPUT
from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.common.logging import LogEventType, session_logger
from openjiuwen.core.common.timing_log import emit_timing
from openjiuwen.core.graph.pregel import TASK_STATUS_INTERRUPT
from openjiuwen.core.graph.store import GraphState, Store
from openjiuwen.core.session import BaseSession, Checkpointer, InteractiveInput, NodeSession
from openjiuwen.core.session.checkpointer.base import (
    SESSION_NAMESPACE_AGENT,
    SESSION_NAMESPACE_AGENT_TEAM,
    SESSION_NAMESPACE_WORKFLOW,
    WORKFLOW_NAMESPACE_GRAPH,
    safe_agent_id,
)
from openjiuwen.core.session.checkpointer.checkpointer import CheckpointerFactory, CheckpointerProvider
from openjiuwen.core.session.checkpointer.jsonl.codec import JsonlEnvelope, decode_line
from openjiuwen.core.session.checkpointer.jsonl.engine import (
    DEFAULT_FSYNC,
    DEFAULT_MAX_SEGMENT_BYTES,
    DEFAULT_MAX_SEGMENT_EVENTS,
    RecoverResult,
    SessionEngineBrokenError,
    SingleSessionJsonlEngine,
    SnapshotRequiredError,
)
from openjiuwen.core.session.checkpointer.jsonl.lock import SessionFileLock, SessionLockConflictError
from openjiuwen.core.session.checkpointer.jsonl.migration_markers import record_deletion, tracks_legacy_deletions
from openjiuwen.core.session.checkpointer.jsonl.path_security import (
    SessionFilePaths,
    resolve_session_files,
    validate_session_id,
)
from openjiuwen.core.session.checkpointer.jsonl.serde import JsonlSerdeError, from_json_safe, to_json_safe
from openjiuwen.core.session.checkpointer.step_delta import (
    StepKind,
    apply_step_context,
    apply_step_state,
    diff_step_context,
    diff_step_state,
    restore_full_state,
    split_step_state,
)
from openjiuwen.core.session.checkpointer.step_storage import StepResume, StepStatus
from openjiuwen.core.session.constants import FORCE_DEL_WORKFLOW_STATE_KEY
from openjiuwen.core.session.vcs.codec import encode_context_state
from openjiuwen.core.session.vcs.models import StateDelta

DEFAULT_MAX_OPEN_HANDLES = 128
DEFAULT_IDLE_TIMEOUT_SECONDS = 300.0

OP_STEP = "step"
OP_FINAL = "final"
OP_INTERRUPT = "interrupt"
OP_UPSERT = "upsert"
OP_CLEAR = "clear"
OP_SNAPSHOT = "snapshot"
_STEP_OPS = (OP_STEP, OP_FINAL, OP_INTERRUPT)

_CONF_KEYS = frozenset(
    {"root", "max_segment_bytes", "max_segment_events", "fsync", "max_open_handles", "idle_timeout_seconds"}
)
_STORAGE_TYPE = "jsonl"


# --------------------------------------------------------------------------- options


def _positive_int(conf: dict, key: str, default: int) -> int:
    value = conf.get(key, default)
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ValueError(f"jsonl checkpointer conf[{key!r}] must be a positive int, got {value!r}")
    return value


@dataclass(frozen=True)
class JsonlCheckpointerOptions:
    """Validated ``conf`` of the ``jsonl`` checkpointer."""

    root: Path
    max_segment_bytes: int = DEFAULT_MAX_SEGMENT_BYTES
    max_segment_events: int = DEFAULT_MAX_SEGMENT_EVENTS
    fsync: bool = DEFAULT_FSYNC
    max_open_handles: int = DEFAULT_MAX_OPEN_HANDLES
    idle_timeout_seconds: float | None = DEFAULT_IDLE_TIMEOUT_SECONDS

    @classmethod
    def from_conf(cls, conf: dict | None) -> "JsonlCheckpointerOptions":
        """Validate ``conf``; raises ``ValueError`` for a missing/invalid key or an unknown key."""
        if not isinstance(conf, dict):
            raise ValueError("jsonl checkpointer conf must be a dict")  # noqa: TRY004 - documented ValueError contract
        unknown = sorted(set(conf) - _CONF_KEYS)
        if unknown:
            raise ValueError(f"unknown jsonl checkpointer conf keys: {unknown}")
        root = conf.get("root")
        if root is None or (isinstance(root, str) and not root.strip()):
            raise ValueError("jsonl checkpointer conf['root'] is required")
        if not isinstance(root, (str, Path)) and not hasattr(root, "__fspath__"):
            raise ValueError(f"jsonl checkpointer conf['root'] must be a path, got {type(root).__name__}")
        root_path = Path(root)
        try:
            root_mode = root_path.stat().st_mode
        except FileNotFoundError:
            root_mode = None
        if root_mode is not None and not stat.S_ISDIR(root_mode):
            raise ValueError(f"jsonl checkpointer root {root_path} exists and is not a directory")
        fsync = conf.get("fsync", DEFAULT_FSYNC)
        if not isinstance(fsync, bool):
            raise ValueError(  # noqa: TRY004 - documented ValueError contract
                f"jsonl checkpointer conf['fsync'] must be a bool, got {fsync!r}"
            )
        idle = conf.get("idle_timeout_seconds", DEFAULT_IDLE_TIMEOUT_SECONDS)
        if idle is not None:
            if isinstance(idle, bool) or not isinstance(idle, (int, float)):
                raise ValueError(
                    f"jsonl checkpointer conf['idle_timeout_seconds'] must be a number or None, got {idle!r}"
                )
            idle = float(idle) if idle > 0 else None
        return cls(
            root=root_path,
            max_segment_bytes=_positive_int(conf, "max_segment_bytes", DEFAULT_MAX_SEGMENT_BYTES),
            max_segment_events=_positive_int(conf, "max_segment_events", DEFAULT_MAX_SEGMENT_EVENTS),
            fsync=fsync,
            max_open_handles=_positive_int(conf, "max_open_handles", DEFAULT_MAX_OPEN_HANDLES),
            idle_timeout_seconds=idle,
        )


# --------------------------------------------------------------------------- in-memory model


@dataclass
class _Entity:
    """In-memory state of one ``(ns, entity_id)``.

    ``snapshot`` is, for ``agent``, the raw baseline ``{"context": encoded, "state": state}`` used for diffing;
    for every other namespace it is the *JSON-safe encoded* snapshot (decoded fresh on each restore, so callers
    never alias the stored copy). ``None`` means "nothing persisted" (a bare step track).
    The remaining fields are the agent step track (``AgentStepStorage._StepTrack`` equivalent).
    """

    snapshot: Any = None
    last_iteration: int = -1
    last_query: str = ""
    last_kind: StepKind | None = None
    status: StepStatus | None = None
    resume: StepResume | None = None


class _SessionHandle:
    """Per-session engine + replayed entity table, guarded by one ``asyncio.Lock``."""

    def __init__(self, session_id: str, now: float) -> None:
        self.session_id = session_id
        self._engine: SingleSessionJsonlEngine | None = None
        self.lock = asyncio.Lock()
        self.entities: dict[tuple[str, str], _Entity] = {}
        self.loaded = False
        self.retired = False
        self.users = 0
        self.last_used = now

    @property
    def engine(self) -> SingleSessionJsonlEngine:
        if self._engine is None:
            raise RuntimeError("session engine not initialized")
        return self._engine

    def create_engine(self, factory: Callable[[str], SingleSessionJsonlEngine]) -> SingleSessionJsonlEngine:
        # Retain the engine before recovery so retiring a failed load releases its writer lock.
        self._engine = factory(self.session_id)
        return self._engine

    async def close(self) -> None:
        if self._engine is not None:
            await self._engine.close()

    def has_live_entity(self) -> bool:
        return any(entity.snapshot is not None for entity in self.entities.values())

    def pinned(self) -> bool:
        """A run in progress or a resume point not consumed yet must stay in memory."""
        return any(
            ns == SESSION_NAMESPACE_AGENT and (entity.status == "active" or entity.resume is not None)
            for (ns, _), entity in self.entities.items()
        )


@dataclass
class _AgentDiff:
    encoded_context: dict
    state: dict
    context_delta: list
    state_delta: StateDelta
    state_full: dict | None
    changed: bool

    @property
    def snapshot(self) -> dict:
        return {"context": self.encoded_context, "state": self.state}


def _status_for(kind: StepKind | None) -> StepStatus:
    if kind == OP_STEP:
        return "resume_pending"
    if kind == OP_INTERRUPT:
        return "interrupted"
    return "idle"


def _set_track(entity: _Entity, kind: StepKind | None, iteration: int, query: str) -> None:
    entity.last_kind = kind
    entity.last_iteration = iteration
    entity.last_query = query
    entity.status = _status_for(kind)
    entity.resume = StepResume(iteration, query) if kind == OP_STEP else None


def _agent_key(agent_id: str) -> tuple[str, str]:
    return SESSION_NAMESPACE_AGENT, agent_id


# --------------------------------------------------------------------------- replay


def _entities_from_snapshot(payload: dict) -> dict[tuple[str, str], _Entity]:
    entities: dict[tuple[str, str], _Entity] = {}
    for item in payload.get("entities") or []:
        ns, entity_id, snapshot = item["ns"], item["entity_id"], item.get("snapshot")
        entity = _Entity()
        if ns == SESSION_NAMESPACE_AGENT:
            entity.snapshot = from_json_safe(snapshot) if snapshot is not None else None
            meta = item.get("track_meta") or {}
            kind = meta.get("last_kind")
            _set_track(entity, kind, meta.get("last_iteration", -1), meta.get("last_query", ""))
        else:
            entity.snapshot = snapshot
        entities[(ns, entity_id)] = entity
    return entities


def _apply_step(entities: dict[tuple[str, str], _Entity], record: JsonlEnvelope) -> None:
    key = (record.ns, record.entity_id)
    entity = entities.get(key) or _Entity()
    base = entity.snapshot or {"context": {}, "state": {}}
    payload = record.payload
    context = apply_step_context(base.get("context") or {}, from_json_safe(payload.get("context") or []))
    state = apply_step_state(
        base.get("state") or {},
        from_json_safe(payload.get("state")) or StateDelta(),
        from_json_safe(payload.get("state_full")),
    )
    entity.snapshot = {"context": context, "state": state}
    _set_track(entity, record.op, payload.get("iteration", -1), payload.get("query", ""))
    entities[key] = entity


def _replay(records: list[JsonlEnvelope]) -> dict[tuple[str, str], _Entity]:
    """Rebuild the entity table by applying ``records`` in file order."""
    entities: dict[tuple[str, str], _Entity] = {}
    for record in records:
        entities = _replay_record(entities, record)
    return entities


def _replay_record(entities: dict[tuple[str, str], _Entity], record: JsonlEnvelope) -> dict[tuple[str, str], _Entity]:
    key = (record.ns, record.entity_id)
    if record.op == OP_SNAPSHOT:
        return _entities_from_snapshot(record.payload)
    if record.op == OP_UPSERT:
        entity = entities.get(key) or _Entity()
        snapshot = record.payload.get("snapshot")
        if record.ns == SESSION_NAMESPACE_AGENT:
            entity.snapshot = from_json_safe(snapshot)
            _set_track(entity, None, entity.last_iteration, entity.last_query)
        else:
            entity.snapshot = snapshot
        entities[key] = entity
    elif record.op in _STEP_OPS and record.ns == SESSION_NAMESPACE_AGENT:
        _apply_step(entities, record)
    elif record.op == OP_CLEAR:
        entities.pop(key, None)
    else:
        session_logger.warning(
            "[jsonl-checkpointer] skipping unknown frame: seq=%s ns=%s op=%s", record.seq, record.ns, record.op
        )
    return entities


def _build_snapshot(entities: dict[tuple[str, str], _Entity]) -> dict:
    """Build the full baseline shared by log rotation and offline import."""
    items = []
    for (ns, entity_id), entity in entities.items():
        if entity.snapshot is None:
            continue
        if ns == SESSION_NAMESPACE_AGENT:
            snapshot = to_json_safe(entity.snapshot)
            meta = {
                "last_iteration": entity.last_iteration,
                "last_query": entity.last_query,
                "last_kind": entity.last_kind,
                "status": entity.status,
                "resume": (
                    {"iteration": entity.resume.iteration, "query": entity.resume.query}
                    if entity.resume is not None
                    else None
                ),
            }
        else:
            snapshot, meta = entity.snapshot, None
        items.append({"ns": ns, "entity_id": entity_id, "snapshot": snapshot, "track_meta": meta})
    return {"entities": items}


def _probe_live_entities(records: list[JsonlEnvelope]) -> bool:
    """Cheap liveness replay (no payload decoding): is any ``(ns, entity_id)`` left un-cleared?"""
    live: set[tuple[str, str]] = set()
    for record in records:
        key = (record.ns, record.entity_id)
        if record.op == OP_SNAPSHOT:
            live = {(item["ns"], item["entity_id"]) for item in (record.payload.get("entities") or [])}
        elif record.op == OP_CLEAR:
            live.discard(key)
        elif record.op in (OP_UPSERT, *_STEP_OPS):
            live.add(key)
    return bool(live)


def _read_frames_readonly(path: Path) -> list[JsonlEnvelope]:
    """Decode frames until the first torn/corrupt one, never modifying the file."""
    frames: list[JsonlEnvelope] = []
    last_seq = -1
    try:
        with open(path, "rb") as handle:
            for raw in handle:
                envelope = decode_line(raw)
                if envelope is None or envelope.seq <= last_seq:
                    break
                frames.append(envelope)
                last_seq = envelope.seq
    except OSError:
        return []
    return frames


def _disk_session_has_entities(paths: SessionFilePaths) -> bool:
    """Read-only probe used by ``session_exists``: creates nothing, takes no lock."""
    if paths.active.is_file():
        frames = _read_frames_readonly(paths.active)
        if frames:
            return _probe_live_entities(frames)
    for archive in reversed(paths.list_archives()):
        frames = _read_frames_readonly(archive)
        if frames:
            return _probe_live_entities(frames)
    return False


def _session_files_exist(paths: SessionFilePaths) -> bool:
    return paths.active.exists() or bool(paths.list_archives())


# --------------------------------------------------------------------------- workflow helpers


def _process_interactive_inputs(session: BaseSession, inputs: InteractiveInput) -> None:
    """Inject interactive inputs into the restored workflow state (same rules as ``WorkflowStorage``)."""
    if inputs.raw_inputs is not None:
        session.state().update_and_commit_workflow_state({INTERACTIVE_INPUT: inputs.raw_inputs})
        return
    if not (hasattr(inputs, "user_inputs") and inputs.user_inputs):
        return
    for node_id, value in inputs.user_inputs.items():
        node_session = NodeSession(session, node_id)
        interactive_input = node_session.state().get(INTERACTIVE_INPUT)
        if isinstance(interactive_input, list):
            interactive_input.append(value)
            node_session.state().update({INTERACTIVE_INPUT: interactive_input})
        else:
            node_session.state().update({INTERACTIVE_INPUT: [value]})
    session.state().commit()


class _WorkflowStoreView:
    """``exists(session)`` adapter for ``Checkpointer.validate_interactive_resume``."""

    def __init__(self, exists_fn: Callable[[BaseSession], Awaitable[bool]]) -> None:
        self._exists_fn = exists_fn

    async def exists(self, session: BaseSession) -> bool:
        return await self._exists_fn(session)


class JsonlGraphStore(Store):
    """``workflow-graph`` domain: one entity per graph namespace inside the session file."""

    def __init__(
        self,
        get_fn: Callable[[str, str], Awaitable[GraphState | None]],
        save_fn: Callable[[str, str, GraphState], Awaitable[None]],
        delete_fn: Callable[[str, str | None], Awaitable[None]],
    ) -> None:
        self._get_fn = get_fn
        self._save_fn = save_fn
        self._delete_fn = delete_fn

    async def get(self, session_id: str, ns: str) -> GraphState | None:
        return await self._get_fn(session_id, ns)

    async def save(self, session_id: str, ns: str, state: GraphState) -> None:
        await self._save_fn(session_id, ns, state)

    async def delete(self, session_id: str, ns: str | None = None) -> None:
        await self._delete_fn(session_id, ns)


# --------------------------------------------------------------------------- checkpointer


class JsonlCheckpointer(Checkpointer):
    """Checkpointer backed by one append-only JSONL event log per session."""

    def __init__(self, options: JsonlCheckpointerOptions, *, monotonic: Callable[[], float] = time.monotonic) -> None:
        self._options = options
        self._tracks_external_legacy_deletions = False
        self._monotonic = monotonic
        self._pool: OrderedDict[str, _SessionHandle] = OrderedDict()
        self._closing: dict[str, asyncio.Future] = {}
        self._pending_active: set[tuple[str, str]] = set()
        self._graph_store = JsonlGraphStore(self._graph_get, self._graph_save, self._graph_delete)
        self._workflow_store_view = _WorkflowStoreView(self._workflow_exists)

    @property
    def options(self) -> JsonlCheckpointerOptions:
        return self._options

    def track_legacy_deletions(self) -> None:
        """Keep deletion markers when the SQLite source is outside the JSONL root."""
        self._tracks_external_legacy_deletions = True

    # ------------------------------------------------------------------ handle pool

    def _new_engine(self, session_id: str) -> SingleSessionJsonlEngine:
        opts = self._options
        return SingleSessionJsonlEngine.for_checkpointer(
            opts.root,
            session_id,
            max_segment_bytes=opts.max_segment_bytes,
            max_segment_events=opts.max_segment_events,
            fsync=opts.fsync,
        )

    async def _recover_engine(
        self, session_id: str, create_engine: Callable[[], SingleSessionJsonlEngine]
    ) -> RecoverResult:
        """Create the local engine and recover its session in one worker dispatch."""
        return await SingleSessionJsonlEngine.recover_new(session_id, create_engine)

    async def _get_handle(self, session_id: str) -> _SessionHandle:
        """Fetch/create the pool handle and count one user. No await after the counter is bumped."""
        while True:
            pending = self._closing.get(session_id)
            if pending is None:
                break
            await asyncio.shield(pending)
        handle = self._pool.get(session_id)
        if handle is None:
            # Publish the lock before yielding so preload and pre_run share path validation too.
            handle = _SessionHandle(session_id, self._monotonic())
            self._pool[session_id] = handle
        self._pool.move_to_end(session_id)
        handle.users += 1
        return handle

    async def _lock_handle(self, session_id: str) -> _SessionHandle:
        while True:
            handle = await self._get_handle(session_id)
            try:
                await handle.lock.acquire()
            except BaseException:
                handle.users -= 1
                raise
            if not handle.retired:
                return handle
            handle.lock.release()  # retired while we queued (release/eviction/broken): take a fresh one
            handle.users -= 1

    async def _retire(self, handle: _SessionHandle) -> None:
        """Drop ``handle`` from the pool and release its fd + lock. Never deletes data files."""
        handle.retired = True
        handle.entities.clear()
        handle.loaded = False
        try:
            await handle.close()
        except Exception:  # noqa: BLE001 - closing must not mask the original error
            session_logger.exception("[jsonl-checkpointer] failed to close engine: session=%s", handle.session_id)
        finally:
            # Keep new readers queued on this handle until the old file lock has been released.
            if self._pool.get(handle.session_id) is handle:
                del self._pool[handle.session_id]

    async def _ensure_loaded(self, handle: _SessionHandle) -> None:
        if handle.loaded:
            return
        try:
            # Resolve mounted paths, acquire the lock and scan without an event
            # loop round trip between filesystem operations.
            emit_timing("jsonl_load_start", session_id=handle.session_id)
            result = await self._recover_engine(handle.session_id, lambda: handle.create_engine(self._new_engine))
            emit_timing("jsonl_replay_start", session_id=handle.session_id)
            handle.entities = _replay(result.records)
            emit_timing("jsonl_replay_end", session_id=handle.session_id)
            if result.from_archive:
                # D1: the recovered state came from an archive; the new active segment needs its own snapshot.
                await handle.engine.rotate_with_snapshot(lambda: self._build_snapshot(handle))
            # Apply any begin_agent_steps() calls recorded before this session was loaded.
            pending_agents = [aid for sid, aid in self._pending_active if sid == handle.session_id]
            for aid in pending_agents:
                self._pending_active.discard((handle.session_id, aid))
                entity = handle.entities.setdefault(_agent_key(aid), _Entity())
                entity.resume = None
                entity.status = "active"
            handle.loaded = True
            emit_timing("jsonl_load_end", session_id=handle.session_id)
        except BaseException:
            await self._retire(handle)
            raise
        session_logger.debug(
            "[jsonl-checkpointer] session loaded: session=%s records=%d entities=%d truncated=%s from_archive=%s",
            handle.session_id,
            len(result.records),
            len(handle.entities),
            result.truncated,
            result.from_archive,
        )

    @asynccontextmanager
    async def _session(self, session_id: str):
        """Exclusive, loaded handle for ``session_id`` (validates the id; raises ``ValueError`` if invalid)."""
        validate_session_id(session_id)
        handle = await self._lock_handle(session_id)
        try:
            try:
                await self._ensure_loaded(handle)
                yield handle
            except SessionEngineBrokenError:
                await self._retire(handle)  # a broken handle must not stay in the pool
                raise
            finally:
                handle.last_used = self._monotonic()
                handle.lock.release()
                handle.users -= 1
        finally:
            await self._evict()

    async def preload_session(self, session_id: str) -> None:
        """Warm the normal handle without changing session state or committing a turn."""
        emit_timing("jsonl_preload_start", session_id=session_id)
        async with self._session(session_id):
            pass
        emit_timing("jsonl_preload_end", session_id=session_id)

    async def _evict(self) -> None:
        """Close the least recently used idle handles beyond capacity or idle timeout. Files are kept."""
        try:
            timeout = self._options.idle_timeout_seconds
            now = self._monotonic()
            for session_id, handle in list(self._pool.items()):
                if handle.retired or self._pool.get(session_id) is not handle:
                    continue
                over_capacity = len(self._pool) > self._options.max_open_handles
                idle = timeout is not None and now - handle.last_used > timeout
                if not (over_capacity or idle):
                    break  # the pool is LRU-ordered: everything after this one is newer
                if handle.users or handle.lock.locked() or handle.pinned():
                    continue
                handle.retired = True
                del self._pool[session_id]
                handle.entities.clear()
                handle.loaded = False
                future = asyncio.ensure_future(self._close_evicted(handle))
                self._closing[session_id] = future
                await asyncio.shield(future)
        except Exception:  # noqa: BLE001 - eviction is best effort
            session_logger.exception("[jsonl-checkpointer] handle eviction failed")

    async def _close_evicted(self, handle: _SessionHandle) -> None:
        try:
            await handle.close()
        except Exception:  # noqa: BLE001
            session_logger.exception(
                "[jsonl-checkpointer] failed to close evicted engine: session=%s", handle.session_id
            )
        finally:
            self._closing.pop(handle.session_id, None)

    async def close(self) -> None:
        """Release every open handle (fds and ``.lock`` files). Data files are untouched."""
        self._pending_active.clear()
        for handle in list(self._pool.values()):
            handle.users += 1
            try:
                async with handle.lock:
                    await self._retire(handle)
            finally:
                handle.users -= 1
        while self._closing:
            pending = list(self._closing.values())
            await asyncio.gather(*(asyncio.shield(fut) for fut in pending), return_exceptions=True)

    # ------------------------------------------------------------------ write primitives

    def _build_snapshot(self, handle: _SessionHandle) -> dict:
        """Full-entity baseline for a segment head; reads memory only (runs on the loop thread)."""
        return _build_snapshot(handle.entities)

    async def _maybe_rotate(self, handle: _SessionHandle) -> None:
        """Roll the segment first (snapshot = baselines *before* the pending event) when a threshold is reached."""
        if handle.engine.should_rotate():
            archive = await handle.engine.rotate_with_snapshot(lambda: self._build_snapshot(handle))
            session_logger.info(
                "[jsonl-checkpointer] segment rotated: session=%s archive=%s", handle.session_id, archive
            )

    @staticmethod
    async def _shielded(coro) -> Any:
        """Run ``coro`` to completion even if the caller is cancelled (append + baseline advance are atomic)."""
        task = asyncio.ensure_future(coro)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            while not task.done():
                try:
                    await asyncio.wait([task])
                except asyncio.CancelledError:
                    continue  # A second cancel must not release handle.lock while commit is in flight.
            if not task.cancelled():
                task.exception()  # mark retrieved
            raise

    async def _commit_event(
        self,
        handle: _SessionHandle,
        ns: str,
        entity_id: str,
        op: str,
        payload: dict,
        commit: Callable[[], None],
    ) -> None:
        """``engine.append`` then ``commit()`` (baseline advance); the baseline never moves if the append fails."""

        async def _run() -> None:
            await handle.engine.append(ns, entity_id, op, payload)
            commit()

        await self._shielded(_run())

    async def _write_snapshot(self, handle: _SessionHandle, ns: str, entity_id: str, raw: Any) -> bool:
        """Whole-entity ``upsert`` for team/workflow/graph. Returns False when ``raw`` cannot be serialized."""
        try:
            encoded = to_json_safe(raw)
        except JsonlSerdeError as exc:
            session_logger.warning(
                "[jsonl-checkpointer] cannot serialize %s state, skipped: session=%s entity=%s error=%s",
                ns,
                handle.session_id,
                entity_id,
                exc,
            )
            return False
        await self._maybe_rotate(handle)

        def commit() -> None:
            handle.entities.setdefault((ns, entity_id), _Entity()).snapshot = encoded

        await self._commit_event(handle, ns, entity_id, OP_UPSERT, {"snapshot": encoded}, commit)
        return True

    async def _clear_entity(self, handle: _SessionHandle, ns: str, entity_id: str) -> bool:
        """Append a ``clear`` tombstone for a persisted entity; a no-op when nothing is stored."""
        entity = handle.entities.get((ns, entity_id))
        if entity is None or entity.snapshot is None:
            handle.entities.pop((ns, entity_id), None)
            return False
        await self._maybe_rotate(handle)

        def commit() -> None:
            handle.entities.pop((ns, entity_id), None)

        await self._commit_event(handle, ns, entity_id, OP_CLEAR, {}, commit)
        return True

    # ------------------------------------------------------------------ agent domain

    @staticmethod
    def _diff_agent(session: BaseSession, entity: _Entity | None) -> _AgentDiff:
        """Diff the live session against the entity baseline. Reads live state; do not await in between."""
        contexts, state = split_step_state(session.state().get_state(copied=False), live=True)
        encoded_context = {cid: encode_context_state(cstate or {}) for cid, cstate in contexts.items()}
        base = entity.snapshot if entity is not None and entity.snapshot is not None else None
        base_context = (base or {}).get("context") or {}
        base_state = (base or {}).get("state") or {}
        context_delta = diff_step_context(base_context, encoded_context)
        state_delta, state_full = diff_step_state(base_state, state)
        if base is None:
            changed = True
        elif state_full is not None:  # dotted/non-str keys: compare whole states
            changed = bool(context_delta) or base_state != state
        else:
            changed = bool(context_delta) or bool(state_delta.set) or bool(state_delta.removed)
        return _AgentDiff(encoded_context, state, context_delta, state_delta, state_full, changed)

    async def _append_agent_record(
        self,
        session: BaseSession,
        handle: _SessionHandle,
        agent_id: str,
        kind: StepKind,
        iteration: int | None = None,
        query: str | None = None,
        diff: _AgentDiff | None = None,
    ) -> None:
        """Append one step/final/interrupt delta record and advance the agent baseline after it is durable."""
        key = _agent_key(agent_id)
        entity = handle.entities.get(key)
        if diff is None:
            await self._maybe_rotate(handle)
            diff = self._diff_agent(session, entity)
        record_iteration = (entity.last_iteration if entity is not None else -1) if iteration is None else iteration
        record_query = (entity.last_query if entity is not None else "") if query is None else query
        payload = {
            "iteration": record_iteration,
            "query": record_query,
            "context": to_json_safe(diff.context_delta),
            "state": to_json_safe(diff.state_delta),
            "state_full": to_json_safe(diff.state_full),
        }

        def commit() -> None:
            # Like AgentStepStorage.append(): baseline + last_* only. ``status`` / ``resume`` are driven by
            # begin/end (and by replay after a restart), so an in-process failed run never resumes itself.
            target = handle.entities.setdefault(key, _Entity())
            target.snapshot = diff.snapshot
            target.last_kind = kind
            target.last_iteration = record_iteration
            target.last_query = record_query

        await self._commit_event(handle, SESSION_NAMESPACE_AGENT, agent_id, kind, payload, commit)

    async def _append_agent_upsert(
        self, session: BaseSession, handle: _SessionHandle, agent_id: str, diff: _AgentDiff
    ) -> None:
        key = _agent_key(agent_id)
        payload = {"snapshot": to_json_safe(diff.snapshot)}

        def commit() -> None:
            target = handle.entities.setdefault(key, _Entity())
            target.snapshot = diff.snapshot
            _set_track(target, None, target.last_iteration, target.last_query)

        await self._commit_event(handle, SESSION_NAMESPACE_AGENT, agent_id, OP_UPSERT, payload, commit)

    async def pre_agent_execute(self, session: BaseSession, inputs):
        """Restore the agent state from the event log, then inject the interactive inputs."""
        agent_id = safe_agent_id(session)
        session_logger.info(
            "Agent checkpoint restore initiated",
            event_type=LogEventType.CHECKPOINT_RESTORE,
            session_id=session.session_id(),
            agent_id=agent_id,
            metadata={"operation": "pre_execute", "storage_type": _STORAGE_TYPE},
        )
        if agent_id is None:
            if inputs is not None:
                session.state().update({INTERACTIVE_INPUT: [inputs]})
            return
        emit_timing("jsonl_restore_start", session_id=session.session_id(), agent_id=agent_id)
        async with self._session(session.session_id()) as handle:
            emit_timing("jsonl_handle_ready", session_id=handle.session_id, agent_id=agent_id)
            entity = handle.entities.get(_agent_key(agent_id))
            if entity is not None and entity.snapshot is not None:
                session.state().set_state(restore_full_state(entity.snapshot))
        if inputs is not None:
            session.state().update({INTERACTIVE_INPUT: [inputs]})
        emit_timing("jsonl_restore_end", session_id=handle.session_id, agent_id=agent_id)

    async def save_agent_step(
        self,
        session: BaseSession,
        iteration: int,
        query: str = "",
        final: bool = False,
    ) -> None:
        agent_id = safe_agent_id(session)
        if agent_id is None:
            return
        async with self._session(session.session_id()) as handle:
            await self._append_agent_record(
                session, handle, agent_id, OP_FINAL if final else OP_STEP, iteration=iteration, query=query
            )

    def begin_agent_steps(self, session: BaseSession) -> StepResume | None:
        agent_id = safe_agent_id(session)
        if agent_id is None:
            return None
        entity = self._loaded_agent_entity(session, create=True)
        if entity is None:
            # Session not loaded yet (or evicted): remember active status for the next load.
            self._pending_active.add((session.session_id(), agent_id))
            return None
        self._pending_active.discard((session.session_id(), agent_id))
        resume, entity.resume = entity.resume, None
        entity.status = "active"
        return resume

    def peek_agent_step_resume(self, session: BaseSession) -> StepResume | None:
        entity = self._loaded_agent_entity(session, create=False)
        return entity.resume if entity is not None else None

    def _loaded_agent_entity(self, session: BaseSession, *, create: bool) -> _Entity | None:
        """Sync access to an already loaded agent track (``pre_agent_execute`` loads the session)."""
        agent_id = safe_agent_id(session)
        if agent_id is None:
            return None
        handle = self._pool.get(session.session_id())
        if handle is None or not handle.loaded or handle.retired:
            return None
        key = _agent_key(agent_id)
        if create:
            return handle.entities.setdefault(key, _Entity())
        return handle.entities.get(key)

    async def end_agent_steps(
        self,
        session: BaseSession,
        interrupted: bool,
        preserve_resume: bool = False,
    ) -> None:
        agent_id = safe_agent_id(session)
        if agent_id is None:
            return
        self._pending_active.discard((session.session_id(), agent_id))
        async with self._session(session.session_id()) as handle:
            entity = handle.entities.setdefault(_agent_key(agent_id), _Entity())
            keep_resume = (
                not interrupted and preserve_resume and entity.last_kind == OP_STEP
            )
            try:
                if interrupted:
                    if entity.last_kind != OP_INTERRUPT:
                        await self._append_agent_record(session, handle, agent_id, OP_INTERRUPT)
                elif keep_resume:
                    pass  # keep the last step record as the resume point
                elif entity.snapshot is not None and entity.last_kind != OP_FINAL:
                    await self._append_agent_record(session, handle, agent_id, OP_FINAL)
            finally:
                # The status is set even when the append failed, like AgentStepStorage.end().
                current = handle.entities.get(_agent_key(agent_id)) or entity
                if interrupted:
                    current.status = "interrupted"
                    current.resume = None
                elif keep_resume:
                    current.status = "resume_pending"
                    current.resume = StepResume(
                        current.last_iteration, current.last_query,
                    )
                else:
                    current.status = "idle"
                    current.resume = None

    async def interrupt_agent_execute(self, session: BaseSession):
        session_logger.info(
            "Agent checkpoint save on interrupt",
            event_type=LogEventType.CHECKPOINT_SAVE,
            session_id=session.session_id(),
            agent_id=safe_agent_id(session),
            metadata={"reason": "interaction_required", "storage_type": _STORAGE_TYPE},
        )
        if safe_agent_id(session) is None:
            return
        await self.end_agent_steps(session, interrupted=True)

    async def post_agent_execute(self, session: BaseSession):
        """Persist the agent state at the end of a run; merges with the step track and skips no-op writes."""
        await self.try_commit_agent(session)

    async def try_commit_agent(self, session: BaseSession) -> bool:
        """Report whether a temporary session can close without repeating the same commit."""
        agent_id = safe_agent_id(session)
        session_logger.info(
            "Agent checkpoint save on completion",
            event_type=LogEventType.CHECKPOINT_SAVE,
            session_id=session.session_id(),
            agent_id=agent_id,
            metadata={"reason": "agent_finished", "storage_type": _STORAGE_TYPE},
        )
        if agent_id is None:
            return False
        try:
            async with self._session(session.session_id()) as handle:
                return await self._post_agent_locked(session, handle, agent_id)
        except (SessionLockConflictError, ValueError, SnapshotRequiredError, SessionEngineBrokenError):
            raise
        except Exception as exc:  # noqa: BLE001 - lifecycle tolerance: ordinary I/O failures do not fail the run
            session_logger.warning(
                "Agent checkpoint save failed, continuing",
                event_type=LogEventType.CHECKPOINT_ERROR,
                session_id=session.session_id(),
                agent_id=agent_id,
                error_message=str(exc),
                metadata={"operation": "post_agent_execute", "storage_type": _STORAGE_TYPE},
            )
            return False

    async def _post_agent_locked(self, session: BaseSession, handle: _SessionHandle, agent_id: str) -> bool:
        log_base = {"session_id": session.session_id(), "agent_id": agent_id}
        entity = handle.entities.get(_agent_key(agent_id))
        persisted = entity is not None and entity.snapshot is not None
        if persisted and entity.status in ("active", "resume_pending"):
            session_logger.debug(
                "Agent steps still in progress, skipping commit",
                event_type=LogEventType.CHECKPOINT_SAVE,
                **log_base,
                metadata={"reason": "step_active", "storage_type": _STORAGE_TYPE},
            )
            return False

        diff = self._diff_agent(session, entity)

        if persisted and entity.status == "interrupted":
            # Keep the post-interrupt memory on disk (append-only; the history is never cleared).
            if diff.changed or entity.last_kind != OP_INTERRUPT:
                await self._maybe_rotate(handle)
                await self._append_agent_record(session, handle, agent_id, OP_INTERRUPT, diff=diff)
            return True
        if persisted and entity.status == "idle":
            if not diff.changed:
                session_logger.debug(
                    "Agent state unchanged since last durable baseline, skipping write",
                    event_type=LogEventType.CHECKPOINT_SAVE,
                    **log_base,
                    metadata={"reason": "no_diff", "storage_type": _STORAGE_TYPE},
                )
                return True
            await self._maybe_rotate(handle)
            await self._append_agent_record(session, handle, agent_id, OP_FINAL, diff=diff)
            return True
        # Direct paths (early checkpoint, fork / rewind, offline permission settlement ...).
        if persisted and not diff.changed:
            return True
        await self._maybe_rotate(handle)
        await self._append_agent_upsert(session, handle, agent_id, diff)
        return True

    # ------------------------------------------------------------------ agent-team domain

    async def pre_agent_team_execute(self, session: BaseSession, inputs):
        session_logger.info(
            "Agent team checkpoint restore initiated",
            event_type=LogEventType.CHECKPOINT_RESTORE,
            session_id=session.session_id(),
            workflow_id=session.team_id(),
            metadata={"operation": "pre_execute", "storage_type": _STORAGE_TYPE},
        )
        async with self._session(session.session_id()) as handle:
            entity = handle.entities.get((SESSION_NAMESPACE_AGENT_TEAM, session.team_id()))
            if entity is not None and entity.snapshot is not None:
                session.state().global_state.set_state(from_json_safe(entity.snapshot))
        if inputs is not None:
            session.state().update_global({INTERACTIVE_INPUT: [inputs]})

    async def post_agent_team_execute(self, session: BaseSession):
        session_logger.info(
            "Agent team checkpoint save on completion",
            event_type=LogEventType.CHECKPOINT_SAVE,
            session_id=session.session_id(),
            workflow_id=session.team_id(),
            metadata={"reason": "team_finished", "storage_type": _STORAGE_TYPE},
        )
        async with self._session(session.session_id()) as handle:
            await self._write_snapshot(
                handle, SESSION_NAMESPACE_AGENT_TEAM, session.team_id(), session.state().get_global(None)
            )

    # ------------------------------------------------------------------ workflow domain

    async def _workflow_exists(self, session: BaseSession) -> bool:
        async with self._session(session.session_id()) as handle:
            entity = handle.entities.get((SESSION_NAMESPACE_WORKFLOW, session.workflow_id()))
            return entity is not None and entity.snapshot is not None

    async def _save_workflow(self, session: BaseSession, handle: _SessionHandle) -> None:
        raw = {
            "state": session.state().get_state(copied=False),
            "updates": session.state().get_updates(),
        }
        await self._write_snapshot(handle, SESSION_NAMESPACE_WORKFLOW, session.workflow_id(), raw)

    def _recover_workflow(self, session: BaseSession, handle: _SessionHandle, inputs: InteractiveInput | None) -> None:
        entity = handle.entities.get((SESSION_NAMESPACE_WORKFLOW, session.workflow_id()))
        stored = from_json_safe(entity.snapshot) if entity is not None and entity.snapshot is not None else {}
        state = stored.get("state")
        if state is not None:
            session.state().set_state(state)
        if inputs is not None:
            _process_interactive_inputs(session, inputs)
        updates = stored.get("updates")
        if updates is not None:
            session.state().set_updates(updates)

    async def pre_workflow_execute(self, session: BaseSession, inputs: InteractiveInput):
        workflow_id = session.workflow_id()
        session_logger.info(
            "Workflow checkpoint restore initiated",
            event_type=LogEventType.CHECKPOINT_RESTORE,
            session_id=session.session_id(),
            workflow_id=workflow_id,
            metadata={"operation": "pre_execute", "storage_type": _STORAGE_TYPE},
        )
        if isinstance(inputs, InteractiveInput):
            await self.validate_interactive_resume(session, self._workflow_store_view, self._graph_store, _STORAGE_TYPE)
            async with self._session(session.session_id()) as handle:
                self._recover_workflow(session, handle, inputs)
            return

        async with self._session(session.session_id()) as handle:
            entity = handle.entities.get((SESSION_NAMESPACE_WORKFLOW, workflow_id))
            if entity is None or entity.snapshot is None:
                return
            if session.config().get_env(FORCE_DEL_WORKFLOW_STATE_KEY, False):
                if workflow_id is None:
                    session_logger.warning(
                        "Workflow ID is None during state cleanup",
                        event_type=LogEventType.CHECKPOINT_ERROR,
                        session_id=session.session_id(),
                        metadata={"operation": "force_delete"},
                    )
                    return
                await self._clear_entity(handle, WORKFLOW_NAMESPACE_GRAPH, workflow_id)
                await self._clear_entity(handle, SESSION_NAMESPACE_WORKFLOW, workflow_id)
                session_logger.info(
                    "Workflow state force deleted",
                    event_type=LogEventType.CHECKPOINT_CLEAR,
                    session_id=session.session_id(),
                    workflow_id=workflow_id,
                    metadata={"reason": "force_delete", "storage_type": _STORAGE_TYPE},
                )
                return
        raise build_error(
            StatusCode.CHECKPOINTER_PRE_WORKFLOW_EXECUTION_ERROR,
            workflow=workflow_id,
            reason="workflow state exists but non-interactive input and cleanup is disabled",
        )

    async def post_workflow_execute(self, session: BaseSession, result, exception):
        workflow_id = session.workflow_id()
        session_id = session.session_id()
        if exception is not None:
            session_logger.info(
                "Workflow checkpoint save on exception",
                event_type=LogEventType.CHECKPOINT_SAVE,
                session_id=session_id,
                workflow_id=workflow_id,
                metadata={"reason": "exception", "storage_type": _STORAGE_TYPE},
            )
            async with self._session(session_id) as handle:
                await self._save_workflow(session, handle)
            raise exception

        if result.get(TASK_STATUS_INTERRUPT) is None:
            session_logger.info(
                "Workflow checkpoint cleared on completion",
                event_type=LogEventType.CHECKPOINT_CLEAR,
                session_id=session_id,
                workflow_id=workflow_id,
                metadata={"reason": "workflow_completed", "storage_type": _STORAGE_TYPE},
            )
            async with self._session(session_id) as handle:
                await self._clear_entity(handle, WORKFLOW_NAMESPACE_GRAPH, workflow_id)
                await self._clear_entity(handle, SESSION_NAMESPACE_WORKFLOW, workflow_id)
        else:
            session_logger.info(
                "Workflow checkpoint save on interrupt",
                event_type=LogEventType.CHECKPOINT_SAVE,
                session_id=session_id,
                workflow_id=workflow_id,
                metadata={"reason": "interaction_required", "storage_type": _STORAGE_TYPE},
            )
            async with self._session(session_id) as handle:
                await self._save_workflow(session, handle)

    # ------------------------------------------------------------------ workflow-graph domain

    def graph_store(self) -> Store:
        return self._graph_store

    async def _graph_get(self, session_id: str, ns: str) -> GraphState | None:
        async with self._session(session_id) as handle:
            entity = handle.entities.get((WORKFLOW_NAMESPACE_GRAPH, ns))
            if entity is None or entity.snapshot is None:
                return None
            try:
                return from_json_safe(entity.snapshot)
            except JsonlSerdeError as exc:
                session_logger.error(
                    "Failed to deserialize graph state",
                    event_type=LogEventType.CHECKPOINT_ERROR,
                    session_id=session_id,
                    error_message=str(exc),
                    metadata={"namespace": ns, "operation": "deserialize"},
                )
                return None

    async def _graph_save(self, session_id: str, ns: str, state: GraphState) -> None:
        async with self._session(session_id) as handle:
            await self._write_snapshot(handle, WORKFLOW_NAMESPACE_GRAPH, ns, state)

    async def _graph_delete(self, session_id: str, ns: str | None) -> None:
        async with self._session(session_id) as handle:
            if ns:
                await self._clear_entity(handle, WORKFLOW_NAMESPACE_GRAPH, ns)
                return
            for graph_ns, entity_id in [key for key in handle.entities if key[0] == WORKFLOW_NAMESPACE_GRAPH]:
                await self._clear_entity(handle, graph_ns, entity_id)

    # ------------------------------------------------------------------ session level

    async def session_exists(self, session_id: str) -> bool:
        """Does the session hold at least one un-cleared entity? Read-only: no file, no lock is created."""
        try:
            validate_session_id(session_id)
        except ValueError:
            return False
        handle = self._pool.get(session_id)
        if handle is not None and handle.loaded and not handle.retired:
            return handle.has_live_entity()
        paths = resolve_session_files(self._options.root, session_id)
        return await asyncio.to_thread(_disk_session_has_entities, paths)

    async def release(self, session_id: str, agent_id: str | None = None):
        """``agent_id``: tombstone one agent entity. Otherwise delete every file of the session."""
        validate_session_id(session_id)
        if agent_id is not None:
            await self._release_agent(session_id, agent_id)
        else:
            await self._release_session(session_id)

    async def _release_agent(self, session_id: str, agent_id: str) -> None:
        session_logger.info(
            "Agent checkpoint cleared",
            event_type=LogEventType.CHECKPOINT_CLEAR,
            session_id=session_id,
            agent_id=agent_id,
            metadata={"operation": "release", "storage_type": _STORAGE_TYPE},
        )
        self._pending_active.discard((session_id, agent_id))
        paths = resolve_session_files(self._options.root, session_id)
        track_deletion = self._tracks_external_legacy_deletions or tracks_legacy_deletions(paths.root)
        if session_id not in self._pool and not await asyncio.to_thread(_session_files_exist, paths):
            if track_deletion:
                def mark_missing() -> None:
                    paths.root.mkdir(parents=True, exist_ok=True)
                    with SessionFileLock(paths.lock, session_id):
                        record_deletion(paths.root, session_id, agent_id)

                await asyncio.to_thread(mark_missing)
            return
        async with self._session(session_id) as handle:
            if track_deletion:
                await self._shielded(asyncio.to_thread(record_deletion, paths.root, session_id, agent_id))
            await self._clear_entity(handle, SESSION_NAMESPACE_AGENT, agent_id)

    async def _release_session(self, session_id: str) -> None:
        session_logger.info(
            "Session cleared",
            event_type=LogEventType.CHECKPOINT_CLEAR,
            session_id=session_id,
            metadata={"operation": "release_all", "storage_type": _STORAGE_TYPE},
        )
        self._pending_active = {item for item in self._pending_active if item[0] != session_id}
        while True:
            pending = self._closing.get(session_id)
            if pending is not None:
                await asyncio.shield(pending)
                continue
            handle = self._pool.get(session_id)
            if handle is None:
                break
            handle.users += 1
            try:
                async with handle.lock:
                    await self._retire(handle)
            finally:
                handle.users -= 1
        paths = resolve_session_files(self._options.root, session_id)
        await asyncio.to_thread(self._delete_session_files, paths)

    def _delete_session_files(self, paths: SessionFilePaths) -> None:
        if self._tracks_external_legacy_deletions:
            paths.root.mkdir(parents=True, exist_ok=True)
        elif not paths.root.is_dir():
            return
        # Hold the single-writer lock while deleting; a live writer elsewhere raises SessionLockConflictError.
        lock = SessionFileLock(paths.lock, paths.session_id)
        track_deletion = self._tracks_external_legacy_deletions or tracks_legacy_deletions(paths.root)
        lock.acquire()
        try:
            if track_deletion:
                record_deletion(paths.root, paths.session_id)
            for archive in paths.list_archives():
                archive.unlink(missing_ok=True)
            paths.active.unlink(missing_ok=True)
            paths.snapshot_tmp.unlink(missing_ok=True)
        finally:
            lock.release()
        if not track_deletion:
            paths.lock.unlink(missing_ok=True)  # Windows cannot delete an open/locked file


# --------------------------------------------------------------------------- provider


@CheckpointerFactory.register("jsonl")
class JsonlCheckpointerProvider(CheckpointerProvider):
    """Provider for ``CheckpointerConfig(type="jsonl", conf=...)``.

    ``conf``: ``root`` (required), ``max_segment_bytes`` (8 MiB), ``max_segment_events`` (1000),
    ``fsync`` (True), ``max_open_handles`` (128), ``idle_timeout_seconds`` (300.0; ``None``/``<=0`` disables).
    """

    async def create(self, conf: dict) -> Checkpointer:
        return JsonlCheckpointer(await asyncio.to_thread(JsonlCheckpointerOptions.from_conf, conf))
