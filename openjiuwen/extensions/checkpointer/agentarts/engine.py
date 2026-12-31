# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Remote AgentArts Session/Messages engine for one ``session_id``.

Same calling contract as :class:`SingleSessionJsonlEngine` (``open`` /
``close`` / ``read_and_recover`` / ``append`` / ``should_rotate`` /
``rotate_with_snapshot``), replacing the local append-only JSONL file with
remote Session Messages:

- One Message row per envelope (``hmsg-<offset>``, ``prev_seq=offset``,
  ``seq=offset+1``, ``skip_extract`` (true by default; when ``extract_enabled``
  is on, projections behave as false and the memory store extracts directly
  from the log), ``meta.harness``, own version ``openjiuwen/v1``); encoding /
  validation live in :mod:`message_codec`;
- ``append`` uses ``prev_seq`` as a conditional append (remote atomic CAS):
  on failure it raises and the cursor does not advance; a retry that hits an
  idempotent receipt counts as committed only after the content is verified
  to match;
- Segment rotation degrades to "append one ``snapshot`` frame": the remote has
  no archive files, replay semantics are guaranteed by the ``snapshot`` frame
  itself (replacing the whole entity table), matching the local effect of a
  new segment starting with a snapshot after rotation;
- Recovery reads everything in ascending seq order, validating identity /
  contiguity / CRC row by row; the remote is an atomic batch write with no
  torn tail — any row failing validation is data corruption, raised directly,
  never truncated or skipped.

``prev_seq`` detects tail-sequence conflicts, but the host must still
guarantee a single writer; when two engine instances write the same Session
concurrently, the later writer gets an explicit conflict error.
"""

import asyncio
import time
from collections.abc import Callable

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import ExecutionError
from openjiuwen.core.common.logging import session_logger
from openjiuwen.core.session.checkpointer.jsonl.codec import (
    JsonlEnvelope,
    build_envelope,
    encode_line,
)
from openjiuwen.core.session.checkpointer.jsonl.engine import (
    DEFAULT_MAX_SEGMENT_BYTES,
    DEFAULT_MAX_SEGMENT_EVENTS,
    RecoverResult,
    SNAPSHOT_ENTITY_ID,
    SNAPSHOT_NS,
    SNAPSHOT_OP,
    SessionEngineBrokenError,
)
from openjiuwen.extensions.checkpointer.agentarts import message_codec
from openjiuwen.extensions.checkpointer.agentarts.client import (
    AgentArtsConflictError,
    AgentArtsMemoryClient,
)
from openjiuwen.extensions.checkpointer.agentarts.message_codec import AgentArtsFrameTooLargeError


class AgentArtsEngineError(ExecutionError, SessionEngineBrokenError):
    """Remote read/write failure (network / invalid state / broken contiguity).

    Unified exception system: reuses the framework-global ``StatusCode.ERROR``
    (shared by all paths — read / write / recover / HTTP — avoiding
    mislabeling scenario codes such as post-agent); the concrete error
    description is carried by this extension's private exception ``message``,
    adding no new error codes to the common package. The
    ``SessionEngineBrokenError`` inheritance is kept (``JsonlCheckpointer``'s
    re-raise list matches it; the remote is the only durable layer, so storage
    failures must not degrade silently), as is the ``fatal_checkpoint_error``
    marker.
    """

    fatal_checkpoint_error = True

    def __init__(self, reason: str, *, cause: BaseException | None = None) -> None:
        super().__init__(StatusCode.ERROR, msg=reason, cause=cause)
        self.args = (str(self.message),)  # keep str(exc) equal to message


class AgentArtsSessionEngine:
    """Remote Messages engine for one ``session_id`` (remote-only layer, no local files)."""

    def __init__(
        self,
        client: AgentArtsMemoryClient,
        session_id: str,
        *,
        max_segment_bytes: int = DEFAULT_MAX_SEGMENT_BYTES,
        max_segment_events: int = DEFAULT_MAX_SEGMENT_EVENTS,
        clock: Callable[[], float] = time.time,
        extract_enabled: bool = False,
        part_limit: int = message_codec.PART_LIMIT,
    ) -> None:
        if not isinstance(max_segment_bytes, int) or isinstance(max_segment_bytes, bool) or max_segment_bytes < 1:
            raise message_codec.AgentArtsConfError(
                f"max_segment_bytes must be a positive int, got {max_segment_bytes!r}"
            )
        if not isinstance(max_segment_events, int) or isinstance(max_segment_events, bool) or max_segment_events < 1:
            raise message_codec.AgentArtsConfError(
                f"max_segment_events must be a positive int, got {max_segment_events!r}"
            )
        if not isinstance(extract_enabled, bool):
            raise message_codec.AgentArtsConfError(f"extract_enabled must be a bool, got {extract_enabled!r}")
        part_limit = message_codec.validate_part_limit(part_limit)
        self._client = client
        self._session_id = session_id
        self._remote_id = message_codec.remote_session_id(session_id)
        self._max_segment_bytes = max_segment_bytes
        self._max_segment_events = max_segment_events
        self._clock = clock
        self._extract_enabled = extract_enabled
        self._part_limit = part_limit
        # Projection baseline: {(ns, entity_id): {context_id: [projected messages]}}.
        # It only affects the projection-increment decision, not recovery
        # (recovery walks the data segments + CRC only).
        self._projection_state: dict[tuple[str, str], dict] = {}
        self._async_lock = asyncio.Lock()
        self._opened = False
        self._recovered = False
        self._next_seq = 0
        self._bytes_since_snapshot = 0
        self._events_since_snapshot = 0

    # -- read-only properties ----------------------------------------------

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def remote_session_id(self) -> str:
        return self._remote_id

    @property
    def next_seq(self) -> int:
        return self._next_seq

    @property
    def bytes_since_snapshot(self) -> int:
        return self._bytes_since_snapshot

    @property
    def events_since_snapshot(self) -> int:
        return self._events_since_snapshot

    def should_rotate(self) -> bool:
        """Net increment (in JSONL line bytes / event count) reached the threshold; a snapshot baseline is needed."""
        return (
            self._bytes_since_snapshot >= self._max_segment_bytes
            or self._events_since_snapshot >= self._max_segment_events
        )

    # -- lifecycle -----------------------------------------------------------

    async def open(self) -> None:
        async with self._async_lock:
            await self._open_locked()

    async def _open_locked(self) -> None:
        if self._opened:
            return
        try:
            await self._client.ensure_session(self._remote_id, self._session_id)
        except AgentArtsEngineError:
            raise
        except Exception as exc:
            raise AgentArtsEngineError(
                f"session {self._session_id!r}: cannot open AgentArts session {self._remote_id!r}: {exc}",
                cause=exc,
            ) from exc
        self._opened = True

    async def _ensure_ready_locked(self) -> None:
        """Open the remote session and, after a close/reopen, reload the cursor
        and projection baseline from the remote (mirrors ``_ensure_ready_locked``
        of :class:`SingleSessionJsonlEngine`).
        """
        await self._open_locked()
        if not self._recovered:
            await self._recover_locked()

    async def close(self) -> None:
        """Discard in-memory cursors and the recovery mark; the next use re-opens and recovers."""
        async with self._async_lock:
            self._opened = False
            self._recovered = False
            self._next_seq = 0
            self._bytes_since_snapshot = 0
            self._events_since_snapshot = 0

    # -- public operations ---------------------------------------------------

    async def append(self, ns: str, entity_id: str, op: str, payload: dict) -> JsonlEnvelope:
        """Durably append one frame; the cursor advances only after the remote confirms.

        Raises :class:`AgentArtsFrameTooLargeError` (over the limit) or
        :class:`AgentArtsEngineError` (network / unrecoverable conflict /
        receipt mismatch).
        """
        async with self._async_lock:
            await self._ensure_ready_locked()
            envelope = build_envelope(self._next_seq, self._clock(), ns, entity_id, op, payload)
            await self._append_envelope_locked(envelope)
            return envelope

    async def read_and_recover(self) -> RecoverResult:
        async with self._async_lock:
            await self._open_locked()
            return await self._recover_locked()

    async def rotate_with_snapshot(self, snapshot_builder: Callable[[], dict]):
        """Append one ``snapshot`` frame as the new baseline; returns ``None`` (no archive files on the remote)."""
        async with self._async_lock:
            await self._ensure_ready_locked()
            payload = snapshot_builder()
            envelope = build_envelope(
                self._next_seq, self._clock(), SNAPSHOT_NS, SNAPSHOT_ENTITY_ID, SNAPSHOT_OP, payload
            )
            await self._append_envelope_locked(envelope)
            self._bytes_since_snapshot = 0
            self._events_since_snapshot = 0
            return None

    # -- internals -------------------------------------------------------------

    async def _append_envelope_locked(self, envelope: JsonlEnvelope) -> None:
        new_messages, advanced = message_codec.plan_projection(envelope, self._projection_state)
        row = message_codec.encode_frame(
            envelope,
            extract_enabled=self._extract_enabled,
            part_limit=self._part_limit,
            new_messages=new_messages,
            byte_budget=message_codec.BATCH_BYTES_LIMIT,
        )
        line_bytes = len(encode_line(envelope))
        body = {
            "messages": [row],
            "prev_seq": envelope.seq,
            "idempotency_key": message_codec.idempotency_key(self._remote_id, envelope.seq),
            "timestamp": int(envelope.ts * 1000),
        }
        body_size = message_codec.encoded_frame_bytes(body)
        if body_size > message_codec.BATCH_BYTES_LIMIT:
            raise AgentArtsFrameTooLargeError(
                f"frame seq={envelope.seq} encoded request is {body_size} bytes, "
                f"limit is {message_codec.BATCH_BYTES_LIMIT}; no large-object API is available"
            )
        try:
            rows = await self._client.add_messages(
                self._remote_id,
                [row],
                prev_seq=envelope.seq,
                key=body["idempotency_key"],
                timestamp_ms=body["timestamp"],
            )
        except AgentArtsConflictError as exc:
            recovered = await self._confirm_idempotent_commit_locked(envelope, row)
            if not recovered:
                raise AgentArtsEngineError(
                    f"session {self._session_id!r}: prev_seq conflict at offset {envelope.seq}: {exc}",
                    cause=exc,
                ) from exc
        except AgentArtsFrameTooLargeError:
            raise
        except AgentArtsEngineError:
            raise
        except Exception as exc:
            raise AgentArtsEngineError(
                f"session {self._session_id!r}: AgentArts append failed at offset {envelope.seq}: {exc}",
                cause=exc,
            ) from exc
        else:
            receipt = rows[0]
            if message_codec.decode_frame(receipt) != envelope:
                raise AgentArtsEngineError(
                    f"session {self._session_id!r}: add_messages receipt "
                    f"(seq={receipt.get('seq')!r}, id={receipt.get('id')!r}) does not match the frame"
                )
            try:
                # Receipt verification: skip_extract, projection content, and (when the server keeps it) the role.
                message_codec.verify_receipt_projections(row, receipt)
            except message_codec.AgentArtsFrameError as exc:
                raise AgentArtsEngineError(
                    f"session {self._session_id!r}: add_messages receipt failed projection verification: {exc}",
                    cause=exc,
                ) from exc
        # The baseline advances only after a successful commit; on failure the
        # old baseline is kept and the next round recomputes the same increment.
        self._projection_state = advanced
        self._next_seq = envelope.seq + 1
        if envelope.op == SNAPSHOT_OP:
            self._bytes_since_snapshot = 0
            self._events_since_snapshot = 0
        else:
            self._bytes_since_snapshot += line_bytes
            self._events_since_snapshot += 1

    async def _confirm_idempotent_commit_locked(self, envelope: JsonlEnvelope, requested_row: dict) -> bool:
        """After a 409, verify whether the row already committed at this position is
        semantically identical to this frame (idempotent-replay confirmation).

        A retry rebuilds the frame at the same ``offset`` (same diff), but
        ``ts`` / ``crc`` change with the clock, and so does the server-side
        request-body digest. The comparison therefore ignores ``ts`` and
        ``crc`` (``ts`` is only an informational timestamp; ``crc`` is
        independently validated by ``decode_line`` on the read path) and
        requires only ``v`` / ``ns`` / ``entity_id`` / ``op`` / ``payload`` /
        ``seq`` to match exactly; it also reuses the successful-receipt
        projection verification (order / count / content / skip_extract /
        outer role), so a commit at the same offset with different projections
        or a different extract flag cannot be confirmed as successful.
        Returns ``False`` on semantic mismatch, and the caller raises the
        conflict error (the handle is then retired, the baseline is reloaded
        from the remote, and the increment self-heals).
        """
        try:
            page = await self._client.list_messages(self._remote_id, limit=1, offset=envelope.seq)
        except Exception:
            return False
        items = page.get("items") if isinstance(page, dict) else None
        if not isinstance(items, list) or len(items) != 1:
            return False
        try:
            committed = message_codec.decode_frame(items[0])
        except message_codec.AgentArtsFrameError:
            return False
        local = {key: value for key, value in envelope.fields_without_crc().items() if key != "ts"}
        remote = {key: value for key, value in committed.fields_without_crc().items() if key != "ts"}
        if local != remote:
            return False
        try:
            message_codec.verify_receipt_projections(requested_row, items[0])
        except message_codec.AgentArtsFrameError:
            return False
        return True

    async def _recover_locked(self) -> RecoverResult:
        try:
            rows = await self._client.collect_messages(self._remote_id)
        except AgentArtsEngineError:
            raise
        except Exception as exc:
            raise AgentArtsEngineError(
                f"session {self._session_id!r}: AgentArts read failed: {exc}",
                cause=exc,
            ) from exc
        records: list[JsonlEnvelope] = []
        bytes_since_snapshot = 0
        events_since_snapshot = 0
        last_seq = -1
        for index, row in enumerate(rows):
            try:
                envelope = message_codec.decode_frame(row)
            except message_codec.AgentArtsFrameError as exc:
                raise AgentArtsEngineError(
                    f"session {self._session_id!r}: AgentArts row {index} failed validation: {exc}",
                    cause=exc,
                ) from exc
            if envelope.seq != last_seq + 1:
                raise AgentArtsEngineError(
                    f"session {self._session_id!r}: AgentArts message sequence is not contiguous "
                    f"(expected offset {last_seq + 1}, got {envelope.seq})"
                )
            records.append(envelope)
            last_seq = envelope.seq
            line_bytes = len(encode_line(envelope))
            if envelope.op == SNAPSHOT_OP:
                bytes_since_snapshot = 0
                events_since_snapshot = 0
            else:
                bytes_since_snapshot += line_bytes
                events_since_snapshot += 1
        self._next_seq = last_seq + 1
        self._bytes_since_snapshot = bytes_since_snapshot
        self._events_since_snapshot = events_since_snapshot
        # Rebuild the projection baseline: replay frame by frame with replay
        # semantics (snapshot/upsert/clear/interrupt share
        # apply_frame_projection with the write path, keeping both baselines
        # identical).
        projection_state: dict[tuple[str, str], dict] = {}
        for record in records:
            message_codec.apply_frame_projection(projection_state, record)
        self._projection_state = projection_state
        session_logger.debug(
            "[agentarts-engine] session recovered: session=%s remote=%s records=%d next_seq=%d",
            self._session_id,
            self._remote_id,
            len(records),
            self._next_seq,
        )
        self._recovered = True
        return RecoverResult(records=records, truncated=False, from_archive=False, source_path=None)
