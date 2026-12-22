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
"""
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import ValidationError

from openjiuwen.core.common.logging import LogEventType, session_logger
from openjiuwen.core.graph.store import create_serializer
from openjiuwen.core.session.checkpointer.base import build_key_with_namespace, safe_agent_id
from openjiuwen.core.session.vcs.codec import encode_context_state
from openjiuwen.core.session.checkpointer.step_delta import (
    STEP_WINDOW_KEY,  # noqa: F401  (re-exported for callers building snapshots)
    StepKind,
    StepRecord,
    apply_step_context,
    apply_step_state,
    build_step_snapshot,  # noqa: F401  (kept for callers that build snapshots directly)
    diff_step_context,
    diff_step_state,
    restore_full_state,
    split_step_state,
)
from openjiuwen.core.session.session import BaseSession

SESSION_NAMESPACE_AGENT_STEP = "agent-step"
SEQ_WIDTH = 20

# Exceptions treated as data/decode corruption during replay: the record's
# payload cannot be turned back into session state. Programming defects
# (KeyError, AttributeError, ...) propagate so they are never silently
# patched over by truncation.
DECODE_ERRORS = (ValidationError, TypeError, ValueError)

StepStatus = Literal["active", "resume_pending", "interrupted", "idle"]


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

    baseline: dict | None = None
    next_seq: int = 0
    last_iteration: int = -1
    last_query: str = ""
    last_kind: StepKind | None = None
    status: StepStatus | None = None
    resume: StepResume | None = None


class AgentStepStorage:
    """Append, replay and clear agent step records on a ``BaseKVStore``."""

    def __init__(self, kv_store):
        self._kv_store = kv_store
        self._serde = create_serializer("pickle")
        self._tracks: dict[tuple[str, str], _StepTrack] = {}

    # --- public API ---

    async def append(
        self,
        session: BaseSession,
        *,
        kind: StepKind,
        iteration: int | None = None,
        query: str | None = None,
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
        track = self._tracks.setdefault((sid, aid), _StepTrack())
        # Read the live state without copying it; the encoded snapshot and
        # the state copy below are all the baseline needs. Nothing awaits
        # between this read and the snapshot being built.
        contexts, state = split_step_state(
            session.state().get_state(copied=False), live=True
        )
        base = track.baseline if track.baseline is not None else {"context": {}, "state": {}}
        encoded_context = {
            cid: encode_context_state(cstate or {}) for cid, cstate in contexts.items()
        }
        snapshot = {"context": encoded_context, "state": state}

        context_delta = diff_step_context(base.get("context") or {}, encoded_context)
        state_delta, state_full = diff_step_state(base.get("state") or {}, state)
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
        from the first record that fails to deserialize. A record that
        deserializes but cannot be decoded back into a valid state (e.g.
        schema-invalid payloads) is treated as corrupt: the first failing
        record is located by scanning prefixes and the records are truncated
        from there, so the usable prefix is restored instead of discarding it,
        and the pre-replay state (already restored from the blob by the
        caller) stays in place when nothing replays. One bad record can
        therefore never wedge the session for good.
        """
        ids = self._ids(session)
        if ids is None:
            return
        sid, aid = ids
        track = self._tracks.get((sid, aid))
        if track is not None and track.baseline is not None:
            try:
                session.state().set_state(restore_full_state(track.baseline))
                return
            except Exception as exc:
                # The in-memory baseline cannot be decoded (e.g. state mutated
                # into an invalid shape mid-run). Drop it and fall through to
                # the on-disk records, which are guarded below.
                self._tracks.pop((sid, aid), None)
                session_logger.warning(
                    "Agent step baseline undecodable, falling back to records",
                    event_type=LogEventType.CHECKPOINT_ERROR,
                    session_id=sid,
                    agent_id=aid,
                    error_message=str(exc),
                    metadata={"storage_type": "persistence"},
                )

        prefix = self._prefix(sid, aid)
        raw = await self._kv_store.get_by_prefix(prefix)
        exact = sorted(
            key for key in raw if key.startswith(prefix) and self.sequence_of(key, prefix) is not None
        )

        records: list[tuple[int, StepRecord]] = []
        for index, key in enumerate(exact):
            try:
                records.append((self.sequence_of(key, prefix), self._deserialize(raw[key])))
            except Exception as exc:
                doomed = exact[index:]
                await self._kv_store.batch_delete(doomed)
                session_logger.warning(
                    "Agent step record unreadable, truncating from %s",
                    key,
                    event_type=LogEventType.CHECKPOINT_ERROR,
                    session_id=sid,
                    agent_id=aid,
                    error_message=str(exc),
                    metadata={"storage_type": "persistence", "deleted_keys": len(doomed)},
                )
                break

        try:
            context, state = self.replay(records)
            session.state().set_state(restore_full_state({"context": context, "state": state}))
        except DECODE_ERRORS as exc:
            # The records unpickle but replay into an undecodable state. The
            # corruption is attributable to the first record whose payload
            # poisons the cumulative context, so keep every record before it:
            # linear-scan prefixes to locate the first failing one, truncate
            # only from there, and continue from the usable prefix. The blob
            # restore already left a usable state in place before this call,
            # which stays in charge when not even the first record replays.
            usable = self._first_failing_prefix(records)
            if usable == len(records):
                # No prefix failed (e.g. the session state rejected a payload
                # the codec itself decodes fine). Nothing to attribute: keep
                # the records on disk and the blob state in place.
                self._tracks.pop((sid, aid), None)
                session_logger.error(
                    "Agent step records corrupted outside replay, keeping blob state",
                    event_type=LogEventType.CHECKPOINT_ERROR,
                    session_id=sid,
                    agent_id=aid,
                    error_message=str(exc),
                    metadata={"storage_type": "persistence", "records": len(records)},
                )
                return
            doomed = exact[usable:]
            await self._kv_store.batch_delete(doomed)
            self._tracks.pop((sid, aid), None)
            session_logger.error(
                "Agent step records corrupted, truncating from index %s (keeping %s/%s)",
                usable,
                usable,
                len(records),
                event_type=LogEventType.CHECKPOINT_ERROR,
                session_id=sid,
                agent_id=aid,
                error_message=str(exc),
                metadata={"storage_type": "persistence", "deleted_keys": len(doomed)},
            )
            if usable == 0:
                return
            records = records[:usable]
            context, state = self.replay(records)
            session.state().set_state(restore_full_state({"context": context, "state": state}))

        if not records:
            self._tracks.pop((sid, aid), None)
            return

        last_seq, last = records[-1]
        self._tracks[(sid, aid)] = _StepTrack(
            baseline={"context": context, "state": state},
            next_seq=last_seq + 1,
            last_iteration=last.iteration,
            last_query=last.query,
            last_kind=last.kind,
            status=self._status_for(last.kind),
            resume=StepResume(last.iteration, last.query) if last.kind == "step" else None,
        )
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
            key for key in sorted(raw) if key.startswith(prefix) and self.sequence_of(key, prefix) is not None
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

    def forget_session(self, session_id: str) -> None:
        """Drop in-process tracks of a whole session after a bulk key delete."""
        for key in [k for k in self._tracks if k[0] == session_id]:
            self._tracks.pop(key, None)

    def begin(self, session: BaseSession) -> StepResume | None:
        """Take the pending resume point (once) and mark the agent active."""
        ids = self._ids(session)
        if ids is None:
            return None
        track = self._tracks.setdefault(ids, _StepTrack())
        resume = track.resume
        track.resume = None
        track.status = "active"
        return resume

    def peek_resume(self, session: BaseSession) -> StepResume | None:
        """Read the pending resume point without consuming it."""
        ids = self._ids(session)
        if ids is None:
            return None
        track = self._tracks.get(ids)
        return track.resume if track is not None else None

    async def end(
        self,
        session: BaseSession,
        *,
        interrupted: bool,
        preserve_resume: bool = False,
    ) -> None:
        """Close the current run, recording why it stopped.

        An ``interrupt`` record is written even when nothing was persisted yet
        (the first round may stop for confirmation before any step completes).
        A ``final`` record is only written when steps exist, so an idle session
        does not accumulate junk. ``preserve_resume`` keeps the last ``step``
        record (no ``final``) and re-arms its resume point, so a run that ended
        on soft-stop recovery exhaustion can be retried from ``iteration + 1``.
        The status is set in ``finally`` so it stays correct even when the
        append fails.
        """
        ids = self._ids(session)
        if ids is None:
            return
        sid, aid = ids
        track = self._tracks.setdefault((sid, aid), _StepTrack())
        keep_resume = (
            not interrupted and preserve_resume and track.last_kind == "step"
        )
        try:
            if interrupted:
                if track.last_kind != "interrupt":
                    await self.append(session, kind="interrupt")
            elif keep_resume:
                pass  # keep the last step record as the resume point
            elif track.baseline is not None and track.last_kind != "final":
                await self.append(session, kind="final")
        finally:
            if interrupted:
                track.status = "interrupted"
                track.resume = None
            elif keep_resume:
                track.status = "resume_pending"
                track.resume = StepResume(track.last_iteration, track.last_query)
            else:
                track.status = "idle"
                track.resume = None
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

    def has_records(self, session: BaseSession) -> bool:
        ids = self._ids(session)
        if ids is None:
            return False
        track = self._tracks.get(ids)
        return track is not None and track.baseline is not None

    # --- internals ---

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
    def sequence_of(key: str, prefix: str = "") -> int | None:
        """Parse a fixed-width step sequence from a storage key or its suffix."""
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
    def replay(records: list[tuple[int, StepRecord]]) -> tuple[dict, dict]:
        """Apply records in order into a fresh encoded context/state pair."""
        context: dict = {}
        state: dict = {}
        for _, record in records:
            context = apply_step_context(context, record.context)
            state = apply_step_state(state, record.state, record.state_full)
        return context, state

    @classmethod
    def _first_failing_prefix(cls, records: list[tuple[int, StepRecord]]) -> int:
        """Return the count of leading records that replay and decode cleanly.

        Linear scan from the shortest prefix: the first prefix whose replay or
        ``restore_full_state`` decode fails marks the record that introduced
        the corruption, so ``count - 1`` records are recoverable. The full
        replay is retried (it failed once already in ``recover``), keeping the
        helper independent of where the caller's attempt stopped.
        """
        for count in range(1, len(records) + 1):
            try:
                context, state = cls.replay(records[:count])
                restore_full_state({"context": context, "state": state})
            except DECODE_ERRORS:
                return count - 1
        return len(records)

    def _serialize(self, record: StepRecord) -> bytes:
        _, blob = self._serde.dumps_typed(record)
        return blob

    def _deserialize(self, blob: Any) -> StepRecord:
        return self._serde.loads_typed(("pickle", blob))
