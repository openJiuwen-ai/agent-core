# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Append-only storage for per-iteration agent step checkpoints.

One KV key per completed ReAct iteration, laid out as
``{session_id}:agent-step:{agent_id}:{seq:020d}``. Keys are only ever appended;
recovery replays them in order from an empty state, so a half-written round
simply never becomes a key.

The process keeps an in-memory baseline per ``(session_id, agent_id)``: the
snapshot that was last written successfully. Diffs are always computed against
that baseline, never against whatever happens to be on disk, so a writer
process can keep appending without re-reading its own records, and a failed
write leaves the baseline untouched for the next round to cover.

In-memory tracks are a bounded LRU cache (see ``OPENJIUWEN_AGENT_STEP_TRACK_MAX``).
Eviction drops only process memory; durable KV keys remain so ``recover`` can
rebuild state. Busy tracks (``active`` / ``resume_pending`` / ``interrupted``)
are never evicted by the LRU path.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
from collections import OrderedDict
from dataclasses import asdict, dataclass, field
from typing import Any, Literal, Union

from pydantic import BaseModel

from openjiuwen.core.common.logging import LogEventType, session_logger
from openjiuwen.core.graph.store import (
    JsonSerializer,
    PickleSerializer,
    RestrictedUnpicklingError,
    Serializer,
    create_serializer,
)
from openjiuwen.core.session.checkpointer.base import build_key_with_namespace, safe_agent_id
from openjiuwen.core.session.checkpointer.step_delta import (
    RangeDelta,
    StepKind,
    StepRecord,
    apply_step_context,
    apply_step_state,
    diff_step_context,
    diff_step_state,
    encode_step_snapshot,
    restore_full_state,
    split_step_state,
)
from openjiuwen.core.session.interaction.interactive_input import InteractiveInput
from openjiuwen.core.session.session import BaseSession
from openjiuwen.core.session.vcs.models import MessageDelta, StateDelta

SESSION_NAMESPACE_AGENT_STEP = "agent-step"
SEQ_WIDTH = 20

# Primary env; swarm alias accepted for deploy convenience.
_TRACK_MAX_ENV = "OPENJIUWEN_AGENT_STEP_TRACK_MAX"
_TRACK_MAX_ENV_ALIAS = "JIUWENSWARM_AGENT_STEP_TRACK_MAX"
_DEFAULT_TRACK_MAX = 128

StepStatus = Literal["active", "resume_pending", "interrupted", "idle"]

# Tracks in these states still need post_agent_execute to merge/clear KV.
# Idle aging / LRU must not drop them or has_records() becomes False and cleanup is skipped.
_BUSY_STEP_STATUSES = frozenset({"active", "resume_pending", "interrupted"})

_UNSET = object()


def _is_lru_evictable(track: _StepTrack) -> bool:
    """Return whether LRU may drop this in-memory track.

    Busy statuses are protected. A track with a baseline but no status yet is
    also protected: ``append`` leaves status unset until ``end``, and evicting
    in that window would recreate empty tracks or skip the final record.
    """
    if track.status in _BUSY_STEP_STATUSES:
        return False
    if track.status is None and track.baseline is not None:
        return False
    return True


def _resolve_track_max() -> int | None:
    """Return the track cap, or None when the LRU limit is disabled.

    ``<= 0`` disables the cap. Missing / blank env uses ``_DEFAULT_TRACK_MAX``.
    """
    for name in (_TRACK_MAX_ENV, _TRACK_MAX_ENV_ALIAS):
        raw = os.environ.get(name)
        if raw is None or not str(raw).strip():
            continue
        try:
            value = int(str(raw).strip())
        except ValueError:
            session_logger.warning(
                "Ignoring non-numeric agent step track max",
                event_type=LogEventType.CHECKPOINT_CLEAR,
                metadata={"env": name, "value": raw, "storage_type": "persistence"},
            )
            continue
        if value <= 0:
            return None
        return value
    return _DEFAULT_TRACK_MAX


class _StepSerializerMismatchError(ValueError):
    """Raised when a step record belongs to an incompatible custom serializer."""


_STRUCTURED_TYPE_KEY = "__structured_type__"
_STRUCTURED_DATA_KEY = "data"
_INTERACTIVE_INPUT_TAG = "InteractiveInput"


def is_builtin_serializer(serializer: Serializer) -> bool:
    """Return True when ``serializer`` is an exact built-in Json/PickleSerializer."""
    return serializer.__class__ in (JsonSerializer, PickleSerializer)


def loads_typed_with_fallback(
    configured: Serializer,
    dump_type_str: str,
    blob_bytes: bytes,
) -> Any:
    """Deserialize typed payload, preferring a custom Serializer before built-in fallback.

    When a custom ``Serializer`` reuses ``"json"`` or ``"pickle"`` as its ``dump_type``,
    ``configured.loads_typed`` is attempted first so custom decoding is not bypassed;
    if it raises or returns ``None``, decoding falls back to the built-in serializer
    for smooth migration from legacy records.
    """
    if dump_type_str in ("json", "pickle"):
        builtin_cls = JsonSerializer if dump_type_str == "json" else PickleSerializer
        if configured.__class__ is builtin_cls:
            return configured.loads_typed((dump_type_str, blob_bytes))
        if not is_builtin_serializer(configured):
            try:
                loaded = configured.loads_typed((dump_type_str, blob_bytes))
            except RestrictedUnpicklingError:
                raise
            except Exception:
                loaded = None
            if loaded is not None:
                return loaded
        return builtin_cls().loads_typed((dump_type_str, blob_bytes))
    return configured.loads_typed((dump_type_str, blob_bytes))


def encode_structured_value(value: Any) -> Any:
    """Non-destructively encode InteractiveInput and Pydantic BaseModel values for JSON."""
    if isinstance(value, InteractiveInput):
        return {
            _STRUCTURED_TYPE_KEY: _INTERACTIVE_INPUT_TAG,
            _STRUCTURED_DATA_KEY: encode_structured_value(value.model_dump(mode="python")),
        }
    if isinstance(value, BaseModel):
        return encode_structured_value(value.model_dump(mode="json"))
    if isinstance(value, dict):
        changed = False
        encoded_dict: dict[Any, Any] = {}
        for key, item in value.items():
            encoded_item = encode_structured_value(item)
            if encoded_item is not item:
                changed = True
            encoded_dict[key] = encoded_item
        return encoded_dict if changed else value
    if isinstance(value, (list, tuple)):
        changed = False
        encoded_items: list[Any] = []
        for item in value:
            encoded_item = encode_structured_value(item)
            if encoded_item is not item:
                changed = True
            encoded_items.append(encoded_item)
        if changed:
            return tuple(encoded_items) if isinstance(value, tuple) else encoded_items
    return value


def decode_structured_value(value: Any) -> Any:
    """Restore tagged InteractiveInput instances after structured deserialization."""
    if isinstance(value, dict):
        if (
            value.get(_STRUCTURED_TYPE_KEY) == _INTERACTIVE_INPUT_TAG
            and _STRUCTURED_DATA_KEY in value
            and len(value) == 2
        ):
            payload = decode_structured_value(value[_STRUCTURED_DATA_KEY])
            if isinstance(payload, dict):
                return InteractiveInput.model_validate(payload)
        changed = False
        decoded_dict: dict[Any, Any] = {}
        for key, item in value.items():
            decoded_item = decode_structured_value(item)
            if decoded_item is not item:
                changed = True
            decoded_dict[key] = decoded_item
        return decoded_dict if changed else value
    if isinstance(value, list):
        changed = False
        decoded_list: list[Any] = []
        for item in value:
            decoded_item = decode_structured_value(item)
            if decoded_item is not item:
                changed = True
            decoded_list.append(decoded_item)
        return decoded_list if changed else value
    return value


@dataclass(frozen=True)
class StepResume:
    """Where a resumed run should start, taken from the last completed step.

    Attributes:
        iteration: Iteration of the last completed step; resume at ``+1``.
        query: User query of the run that last step belongs to.
    """

    iteration: int
    query: str


@dataclass
class _StepTrack:
    """In-process bookkeeping for one ``(session_id, agent_id)`` pair."""

    write_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False, compare=False)
    baseline: dict | None = None
    next_seq: int = 0
    last_iteration: int = -1
    last_query: str = ""
    last_kind: StepKind | None = None
    status: StepStatus | None = None
    resume: StepResume | None = None
    full_state_logged: bool = False


class AgentStepStorage:
    """Append, replay and clear agent step records on a ``BaseKVStore``."""

    def __init__(self, kv_store, serializer: Union[str, Serializer] = "pickle", *, track_max: Any = _UNSET):
        self._kv_store = kv_store
        if isinstance(serializer, Serializer):
            self._serde: Serializer = serializer
        elif isinstance(serializer, str):
            self._serde = create_serializer(serializer)
        else:
            raise ValueError(f"Unsupported serializer configuration: {type(serializer).__name__}")
        # OrderedDict: coldest at the front, hottest at the end.
        self._tracks: OrderedDict[tuple[str, str], _StepTrack] = OrderedDict()
        if track_max is _UNSET:
            self._track_max = _resolve_track_max()
        else:
            self._track_max = track_max

    # --- public API ---

    async def append(
        self,
        session: BaseSession,
        *,
        kind: StepKind,
        iteration: int | None = None,
        query: str | None = None,
    ) -> None:
        """Serialize writes so concurrent commits cannot reuse a sequence number."""
        ids = self._ids(session)
        if ids is None:
            return
        track = self._ensure_track(ids)
        async with track.write_lock:
            await self._append_locked(session, kind=kind, iteration=iteration, query=query)

    async def flush_state(self, session: BaseSession) -> None:
        """Persist state changes without advancing the completed iteration or context."""
        ids = self._ids(session)
        track = self._tracks.get(ids) if ids is not None else None
        if track is None:
            return
        async with track.write_lock:
            if track.last_kind is not None:
                await self._append_locked(session, kind=track.last_kind, state_only=True)

    async def _append_locked(
        self,
        session: BaseSession,
        *,
        kind: StepKind,
        iteration: int | None = None,
        query: str | None = None,
        state_only: bool = False,
    ) -> None:
        """Append one record for the session's current state.

        The baseline only advances after the KV write returns, so a failed
        write leaves the next record to cover both rounds.

        Raises:
            Exception: Whatever the KV store raised; the step is not recorded.
        """
        ids = self._ids(session)
        if ids is None:
            return
        sid, aid = ids
        key = (sid, aid)
        track = self._ensure_track(key)
        # Read the live state without copying it; the encoded snapshot and
        # the state copy below are all the baseline needs. Nothing awaits
        # between this read and the snapshot being built.
        contexts, state = split_step_state(
            session.state().get_state(copied=False), live=True
        )
        base = track.baseline if track.baseline is not None else {"context": {}, "state": {}}
        snapshot = encode_step_snapshot(contexts, state)
        if state_only:
            snapshot["context"] = base.get("context") or {}

        context_delta = diff_step_context(base.get("context") or {}, snapshot["context"])
        state_delta, state_full = diff_step_state(base.get("state") or {}, state)
        has_state_changes = bool(state_delta.set or state_delta.removed)
        if state_only and state_full is None and not has_state_changes:
            return
        if state_full is not None and not track.full_state_logged:
            # Dotted / non-str state keys cannot be expressed as vcs paths, so
            # every record from here on carries the whole state. Surface it
            # once so a larger-than-expected checkpoint is explainable.
            track.full_state_logged = True
            session_logger.warning(
                "Agent step state fell back to full snapshot",
                event_type=LogEventType.CHECKPOINT_SAVE,
                session_id=sid,
                agent_id=aid,
                metadata={"storage_type": "persistence", "reason": "state_full_fallback"},
            )
        record_iteration = track.last_iteration if iteration is None else iteration
        record_query = track.last_query if query is None else query
        seq = track.next_seq
        record = StepRecord(
            seq=seq,
            iteration=record_iteration,
            kind=kind,
            query=record_query,
            context=context_delta,
            state=state_delta,
            state_full=state_full,
        )

        await self._kv_store.set(self._key(sid, aid, seq), self._serialize(record))

        track.baseline = snapshot
        track.next_seq = seq + 1
        track.last_iteration = record_iteration
        track.last_query = record_query
        track.last_kind = kind
        self._touch(key)
        self._evict_overflow()
        session_logger.debug(
            "Agent step record appended",
            event_type=LogEventType.CHECKPOINT_SAVE,
            session_id=sid,
            agent_id=aid,
            metadata={"storage_type": "persistence", "kind": kind, "seq": seq},
        )

    async def recover(self, session: BaseSession) -> None:
        """Rebuild the session state from the step records on disk.

        A writer process restores from its in-memory baseline without touching
        the store at all. Any other process replays keys in order and truncates
        from the first record that fails to deserialize.
        """
        ids = self._ids(session)
        if ids is None:
            return
        sid, aid = ids
        key = (sid, aid)
        track = self._tracks.get(key)
        if track is not None and track.baseline is not None:
            session.state().set_state(restore_full_state(track.baseline))
            self._touch(key)
            return

        prefix = self._prefix(sid, aid)
        raw = await self._kv_store.get_by_prefix(prefix)
        exact = sorted(
            key_ for key_ in raw if key_.startswith(prefix) and self._seq_of(key_, prefix) is not None
        )

        records: list[tuple[int, StepRecord]] = []
        for index, store_key in enumerate(exact):
            try:
                records.append((self._seq_of(store_key, prefix), self._deserialize(raw[store_key])))
            except RestrictedUnpicklingError as exc:
                session_logger.error(
                    "Agent step record rejected by restricted unpickler; preserving stored records",
                    event_type=LogEventType.CHECKPOINT_ERROR,
                    session_id=sid,
                    agent_id=aid,
                    error_message=str(exc),
                    metadata={"storage_type": "persistence", "key": store_key, "fail_closed": True},
                )
                raise
            except _StepSerializerMismatchError as exc:
                session_logger.error(
                    "Agent step record serializer mismatch on %s; keeping records intact",
                    store_key,
                    event_type=LogEventType.CHECKPOINT_ERROR,
                    session_id=sid,
                    agent_id=aid,
                    error_message=str(exc),
                    metadata={"storage_type": "persistence"},
                )
                raise
            except Exception as exc:
                doomed = exact[index:]
                await self._kv_store.batch_delete(doomed)
                session_logger.warning(
                    "Agent step record unreadable, truncating from %s",
                    store_key,
                    event_type=LogEventType.CHECKPOINT_ERROR,
                    session_id=sid,
                    agent_id=aid,
                    error_message=str(exc),
                    metadata={"storage_type": "persistence", "deleted_keys": len(doomed)},
                )
                break

        context: dict = {}
        state: dict = {}
        for _, record in records:
            context = apply_step_context(context, record.context)
            state = apply_step_state(state, record.state, record.state_full)
        session.state().set_state(restore_full_state({"context": context, "state": state}))

        if not records:
            self._tracks.pop(key, None)
            return

        last_seq, last = records[-1]
        self._tracks[key] = _StepTrack(
            baseline={"context": context, "state": state},
            next_seq=last_seq + 1,
            last_iteration=last.iteration,
            last_query=last.query,
            last_kind=last.kind,
            status=self._status_for(last.kind),
            resume=StepResume(last.iteration, last.query) if last.kind == "step" else None,
        )
        self._touch(key)
        self._evict_overflow()
        session_logger.debug(
            "Agent step records replayed",
            event_type=LogEventType.CHECKPOINT_RESTORE,
            session_id=sid,
            agent_id=aid,
            metadata={"storage_type": "persistence", "records": len(records)},
        )

    async def clear(self, session_id: str, agent_id: str) -> None:
        """Delete every step record of one agent in one session.

        Matching is done in Python on the exact prefix because
        ``delete_by_prefix`` compiles the prefix into a LIKE pattern, where
        ``_`` and ``%`` inside a session or agent id would match too much.
        """
        prefix = self._prefix(session_id, agent_id)
        raw = await self._kv_store.get_by_prefix(prefix)
        exact = [
            key for key in sorted(raw) if key.startswith(prefix) and self._seq_of(key, prefix) is not None
        ]
        if exact:
            await self._kv_store.batch_delete(exact)
        self._tracks.pop((session_id, agent_id), None)
        session_logger.debug(
            "Agent step records cleared",
            event_type=LogEventType.CHECKPOINT_CLEAR,
            session_id=session_id,
            agent_id=agent_id,
            metadata={"storage_type": "persistence", "deleted_keys": len(exact)},
        )

    def forget_session(self, session_id: str, *, force: bool = True) -> None:
        """Drop in-process tracks of a whole session.

        Args:
            session_id: Session whose in-memory tracks should be dropped.
            force: When True (default), drop every track — used after
                ``release`` has already deleted durable keys. When False,
                keep tracks whose status is still ``active`` /
                ``resume_pending`` / ``interrupted`` so a later
                ``post_agent_execute`` can still merge the blob and clear
                step keys.
        """
        for key in [k for k in self._tracks if k[0] == session_id]:
            if not force:
                track = self._tracks.get(key)
                if track is not None and not _is_lru_evictable(track):
                    session_logger.warning(
                        "Skip forgetting in-flight agent step track",
                        event_type=LogEventType.CHECKPOINT_CLEAR,
                        session_id=session_id,
                        agent_id=key[1],
                        metadata={
                            "storage_type": "persistence",
                            "reason": "step_busy",
                            "status": track.status,
                        },
                    )
                    continue
            self._tracks.pop(key, None)

    def begin(self, session: BaseSession) -> StepResume | None:
        """Take the pending resume point (once) and mark the agent active."""
        ids = self._ids(session)
        if ids is None:
            return None
        track = self._ensure_track(ids)
        resume = track.resume
        track.resume = None
        track.status = "active"
        self._evict_overflow()
        return resume

    def peek_resume(self, session: BaseSession) -> StepResume | None:
        """Read the pending resume point without consuming it."""
        ids = self._ids(session)
        if ids is None:
            return None
        track = self._tracks.get(ids)
        return track.resume if track is not None else None

    async def end(self, session: BaseSession, *, interrupted: bool) -> None:
        """Close the current run, recording why it stopped.

        An ``interrupt`` record is written even when nothing was persisted yet
        (the first round may stop for confirmation before any step completes).
        A ``final`` record is only written when steps exist, so an idle session
        does not accumulate junk. The status is set in ``finally`` so it stays
        correct even when the append fails.
        """
        ids = self._ids(session)
        if ids is None:
            return
        sid, aid = ids
        key = (sid, aid)
        track = self._ensure_track(key)
        try:
            if interrupted:
                if track.last_kind != "interrupt":
                    await self.append(session, kind="interrupt")
            elif track.baseline is not None and track.last_kind != "final":
                await self.append(session, kind="final")
        finally:
            # append may have refreshed the same track object via _ensure_track.
            track = self._tracks.get(key) or track
            track.status = "interrupted" if interrupted else "idle"
            track.resume = None
            if key in self._tracks:
                self._touch(key)
            self._evict_overflow()
            session_logger.debug(
                "Agent steps ended",
                event_type=LogEventType.CHECKPOINT_SAVE,
                session_id=sid,
                agent_id=aid,
                metadata={"storage_type": "persistence", "interrupted": interrupted},
            )

    def status(self, session: BaseSession) -> StepStatus | None:
        ids = self._ids(session)
        if ids is None:
            return None
        track = self._tracks.get(ids)
        return track.status if track is not None else None

    def settle(self, session: BaseSession) -> None:
        """Mark a replayed run idle without writing or deleting a record.

        A host that disabled iteration checkpoints never begins a new track, so
        a ``resume_pending`` track replayed from an older run would otherwise
        keep ``post_agent_execute`` from merging the blob and clearing the
        records. The recovered context stays in the session; only the resume
        point is dropped.
        """
        ids = self._ids(session)
        if ids is None:
            return
        track = self._tracks.get(ids)
        if track is None or track.status != "resume_pending":
            return
        track.status = "idle"
        track.resume = None
        self._touch(ids)
        session_logger.debug(
            "Agent steps settled without a new record",
            event_type=LogEventType.CHECKPOINT_CLEAR,
            session_id=ids[0],
            agent_id=ids[1],
            metadata={"storage_type": "persistence"},
        )

    def has_records(self, session: BaseSession) -> bool:
        ids = self._ids(session)
        if ids is None:
            return False
        track = self._tracks.get(ids)
        return track is not None and track.baseline is not None

    # --- internals ---

    def _ensure_track(self, key: tuple[str, str]) -> _StepTrack:
        track = self._tracks.get(key)
        if track is None:
            track = _StepTrack()
            self._tracks[key] = track
        else:
            self._tracks.move_to_end(key)
        return track

    def _touch(self, key: tuple[str, str]) -> None:
        if key in self._tracks:
            self._tracks.move_to_end(key)

    def _evict_overflow(self) -> None:
        """Drop coldest non-busy tracks until ``len(_tracks) <= _track_max``."""
        if self._track_max is None:
            return
        while len(self._tracks) > self._track_max:
            victim: tuple[str, str] | None = None
            for key, track in self._tracks.items():
                if _is_lru_evictable(track):
                    victim = key
                    break
            if victim is None:
                session_logger.warning(
                    "Agent step track cache over capacity with only busy tracks",
                    event_type=LogEventType.CHECKPOINT_CLEAR,
                    metadata={
                        "storage_type": "persistence",
                        "reason": "lru_all_busy",
                        "tracks": len(self._tracks),
                        "track_max": self._track_max,
                    },
                )
                return
            evicted = self._tracks.pop(victim, None)
            session_logger.debug(
                "Agent step track evicted by LRU",
                event_type=LogEventType.CHECKPOINT_CLEAR,
                session_id=victim[0],
                agent_id=victim[1],
                metadata={
                    "storage_type": "persistence",
                    "reason": "lru_overflow",
                    "status": None if evicted is None else evicted.status,
                    "tracks": len(self._tracks),
                    "track_max": self._track_max,
                },
            )

    @staticmethod
    def _ids(session: BaseSession) -> tuple[str, str] | None:
        """Return ``(session_id, agent_id)``, or None when there is no agent id.

        Standalone agent sessions may be built without a card; they have no
        agent id to key records by, so step storage is a no-op for them.
        """
        agent_id = safe_agent_id(session)
        if agent_id is None:
            return None
        return session.session_id(), agent_id

    @staticmethod
    def _prefix(session_id: str, agent_id: str) -> str:
        return build_key_with_namespace(session_id, SESSION_NAMESPACE_AGENT_STEP, agent_id) + ":"

    @staticmethod
    def _key(session_id: str, agent_id: str, seq: int) -> str:
        return build_key_with_namespace(
            session_id, SESSION_NAMESPACE_AGENT_STEP, agent_id, f"{seq:0{SEQ_WIDTH}d}"
        )

    @staticmethod
    def _seq_of(key: str, prefix: str) -> int | None:
        suffix = key[len(prefix):] if key.startswith(prefix) else ""
        if len(suffix) == SEQ_WIDTH and suffix.isdigit():
            return int(suffix)
        return None

    @staticmethod
    def _status_for(kind: StepKind) -> StepStatus:
        if kind == "step":
            return "resume_pending"
        if kind == "interrupt":
            return "interrupted"
        return "idle"

    @staticmethod
    def _encode_record_json(record: StepRecord) -> dict[str, Any]:
        encoded_context: list[dict[str, Any]] = []
        for delta in record.context:
            if isinstance(delta, RangeDelta):
                encoded_context.append(asdict(delta))
            else:
                encoded_context.append(delta.model_dump())
        encoded_state: dict[str, Any] = {
            "set": encode_structured_value(record.state.set),
            "removed": list(record.state.removed),
        }
        if record.state.path_encoding != 1:
            encoded_state["path_encoding"] = record.state.path_encoding
        return {
            "seq": record.seq,
            "iteration": record.iteration,
            "kind": record.kind,
            "query": record.query,
            "context": encoded_context,
            "state": encoded_state,
            "state_full": encode_structured_value(record.state_full),
        }

    @staticmethod
    def _decode_record_json(data: dict[str, Any]) -> StepRecord:
        context: list[MessageDelta | RangeDelta] = []
        for item in data.get("context") or []:
            if not isinstance(item, dict):
                raise ValueError("Invalid JSON step context delta")
            if item.get("kind") == "replace_range":
                context.append(RangeDelta(**item))
            else:
                context.append(MessageDelta.model_validate(item))
        raw_state = decode_structured_value(data.get("state") or {})
        state = StateDelta.model_validate(raw_state)
        return StepRecord(
            seq=data["seq"],
            iteration=data["iteration"],
            kind=data["kind"],
            query=data["query"],
            context=context,
            state=state,
            state_full=decode_structured_value(data.get("state_full")),
        )

    def _serialize(self, record: StepRecord) -> str | bytes:
        if self._serde.__class__ is PickleSerializer:
            _, blob = self._serde.dumps_typed(record)
            return blob
        dump_type, blob = self._serde.dumps_typed(self._encode_record_json(record))
        dump_type_str = dump_type.decode("utf-8") if isinstance(dump_type, bytes) else str(dump_type)
        if self._serde.__class__ is JsonSerializer and dump_type_str == "json":
            return blob.decode("utf-8") if isinstance(blob, (bytes, bytearray)) else str(blob)
        if isinstance(blob, str):
            envelope = {
                "__step_dump_type__": dump_type_str,
                "__step_encoding__": "str",
                "__step_payload__": blob,
            }
        else:
            envelope = {
                "__step_dump_type__": dump_type_str,
                "__step_encoding__": "b64",
                "__step_payload__": base64.b64encode(bytes(blob)).decode("ascii"),
            }
        return json.dumps(envelope, ensure_ascii=False)

    def _deserialize(self, blob: Any) -> StepRecord:
        if isinstance(blob, str):
            raw_text = blob
            raw_bytes = blob.encode("utf-8")
            is_json_candidate = True
        elif isinstance(blob, (bytes, bytearray)):
            raw_bytes = bytes(blob)
            is_json_candidate = raw_bytes.lstrip().startswith(b"{")
            raw_text = raw_bytes.decode("utf-8") if is_json_candidate else ""
        else:
            raise ValueError(f"Unsupported step record blob type: {type(blob).__name__}")

        if is_json_candidate:
            parsed = json.loads(raw_text)
            if not isinstance(parsed, dict):
                raise ValueError("Invalid JSON step record payload")
            if "__step_dump_type__" in parsed and "__step_payload__" in parsed:
                dump_type_str = str(parsed["__step_dump_type__"])
                enc = parsed.get("__step_encoding__", "b64")
                payload_val = parsed["__step_payload__"]
                payload_bytes = (
                    payload_val.encode("utf-8")
                    if enc == "str"
                    else base64.b64decode(payload_val)
                )
                try:
                    loaded = loads_typed_with_fallback(self._serde, dump_type_str, payload_bytes)
                except Exception as exc:
                    raise _StepSerializerMismatchError(
                        f"Configured serializer raised while decoding step record "
                        f"dump_type={dump_type_str!r}: {exc}"
                    ) from exc
                if loaded is None:
                    raise _StepSerializerMismatchError(
                        f"Configured serializer cannot decode step record dump_type={dump_type_str!r}"
                    )
                if isinstance(loaded, StepRecord):
                    return loaded
                if isinstance(loaded, dict):
                    return self._decode_record_json(loaded)
                raise ValueError("Invalid custom step record payload")
            data = loads_typed_with_fallback(self._serde, "json", raw_bytes)
            if not isinstance(data, dict):
                raise ValueError("Invalid JSON step record payload")
            return self._decode_record_json(data)

        record = loads_typed_with_fallback(self._serde, "pickle", raw_bytes)
        if not isinstance(record, StepRecord):
            raise ValueError("Invalid pickle step record payload")
        return record
