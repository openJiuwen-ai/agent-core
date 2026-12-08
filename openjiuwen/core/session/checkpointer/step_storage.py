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

from openjiuwen.core.common.logging import LogEventType, session_logger
from openjiuwen.core.graph.store import create_checkpoint_serializer
from openjiuwen.core.session.checkpointer.base import build_key_with_namespace, safe_agent_id
from openjiuwen.core.session.checkpointer.step_delta import (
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
from openjiuwen.core.session.session import BaseSession

SESSION_NAMESPACE_AGENT_STEP = "agent-step"
SEQ_WIDTH = 20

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
    full_state_logged: bool = False


class AgentStepStorage:
    """Append, replay and clear agent step records on a ``BaseKVStore``."""

    def __init__(self, kv_store):
        self._kv_store = kv_store
        # 统一序列化器入口：OPENJIWEN_CHECKPOINT_SERIALIZER（默认 json），
        # 见 openjiuwen.core.graph.store.serde.create_checkpoint_serializer。
        self._serde = create_checkpoint_serializer()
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
        snapshot = encode_step_snapshot(contexts, state)

        context_delta = diff_step_context(base.get("context") or {}, snapshot["context"])
        state_delta, state_full = diff_step_state(base.get("state") or {}, state)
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
        the store at all. Any other process replays keys in order and skips
        records that fail to deserialize; unreadable records are kept on disk
        and never deleted, so no recoverable history is lost.
        """
        ids = self._ids(session)
        if ids is None:
            return
        sid, aid = ids
        track = self._tracks.get((sid, aid))
        if track is not None and track.baseline is not None:
            session.state().set_state(restore_full_state(track.baseline))
            return

        prefix = self._prefix(sid, aid)
        raw = await self._kv_store.get_by_prefix(prefix)
        exact = sorted(
            key for key in raw if key.startswith(prefix) and self._seq_of(key, prefix) is not None
        )

        records: list[tuple[int, StepRecord]] = []
        for key in exact:
            try:
                records.append((self._seq_of(key, prefix), self._deserialize(raw[key])))
            except Exception as exc:
                # 解析失败：跳过该条并告警，历史记录一律保留在盘上，严禁删除
                # （评审要求 recover 不得清账）。HMAC fail-closed 等安全语义
                # 不变——校验失败仍走本分支，记录不会被静默接受。
                session_logger.warning(
                    "Agent step record unreadable, skipping %s",
                    key,
                    event_type=LogEventType.CHECKPOINT_ERROR,
                    session_id=sid,
                    agent_id=aid,
                    error_message=str(exc),
                    metadata={"storage_type": "persistence"},
                )
                continue

        context: dict = {}
        state: dict = {}
        for _, record in records:
            context = apply_step_context(context, record.context)
            state = apply_step_state(state, record.state, record.state_full)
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
        track = self._tracks.setdefault((sid, aid), _StepTrack())
        try:
            if interrupted:
                if track.last_kind != "interrupt":
                    await self.append(session, kind="interrupt")
            elif track.baseline is not None and track.last_kind != "final":
                await self.append(session, kind="final")
        finally:
            track.status = "interrupted" if interrupted else "idle"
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

    def _serialize(self, record: StepRecord) -> bytes:
        dump_type, blob = self._serde.dumps_typed(record)
        # dump_type 与 blob 一起持久化（形如 b"json:<blob>"），读回时以记录
        # 自带的前缀为准，不再依赖当前进程的序列化器环境配置；dump_type
        # 不含 ':'，首个 ':' 即分隔符，其后是完整的原始 blob。
        return dump_type.encode("utf-8") + b":" + blob

    def _deserialize(self, blob: Any) -> StepRecord:
        if isinstance(blob, bytes) and blob.startswith((b"json:", b"pickle:")):
            dump_type, _, payload = blob.partition(b":")
            return self._serde.loads_typed((dump_type.decode("utf-8"), payload))
        # 旧格式记录无前缀：回退按当前序列化器的 dump_type 读取（向后兼容）。
        return self._serde.loads_typed((self._serde.dump_type, blob))
