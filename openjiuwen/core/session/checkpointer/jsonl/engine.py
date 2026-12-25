# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""Single-session JSONL file engine (pure file layer, no checkpointer semantics).

Responsibilities:

* append CRC32-framed lines with *synchronous durability*: ``append()`` returns
  only after ``write`` (+ ``fsync`` when enabled) succeeded, and only then are
  ``next_seq`` and the segment counters advanced;
* recover after a crash: scan the active segment line by line in binary mode,
  stop at the first torn/corrupt frame and ``truncate`` the file there (never
  skip a bad frame, never fabricate tail events);
* rotate the active segment atomically behind a ``snapshot`` baseline frame once
  the *net increment since the last snapshot* reaches the byte or event threshold;
* hold the single-writer ``.lock`` for the lifetime of the engine.

All blocking file work runs in the loop's default executor under one per-engine
``asyncio.Lock`` so appends / recovery / rotation of one session are serialized.
No background queue is used on purpose.
"""

import asyncio
import os
import sys
import time
from collections.abc import Callable
from contextvars import copy_context
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Self

from openjiuwen.core.common.logging import session_logger
from openjiuwen.core.common.timing_log import emit_timing
from openjiuwen.core.session.checkpointer.jsonl.codec import (
    JsonlEnvelope,
    build_envelope,
    decode_line,
    encode_line,
)
from openjiuwen.core.session.checkpointer.jsonl.lock import SessionFileLock
from openjiuwen.core.session.checkpointer.jsonl.path_security import (
    SessionFilePaths,
    resolve_session_files,
)

DEFAULT_MAX_SEGMENT_BYTES = 8 * 1024 * 1024
DEFAULT_MAX_SEGMENT_EVENTS = 1000
DEFAULT_FSYNC = True

SNAPSHOT_OP = "snapshot"
SNAPSHOT_NS = "session"
SNAPSHOT_ENTITY_ID = "*"

_O_BINARY = getattr(os, "O_BINARY", 0)


class SnapshotRequiredError(RuntimeError):
    """``append`` was attempted while the engine recovered from an archive and has no active snapshot yet."""


class SessionEngineBrokenError(RuntimeError):
    """The active file could not be restored to a known-good state after an I/O failure."""


@dataclass(frozen=True)
class RecoverResult:
    """Outcome of :meth:`SingleSessionJsonlEngine.read_and_recover`.

    Attributes:
        records: Valid frames of the recovery source, in file order.
        truncated: Whether this recovery physically truncated a torn/corrupt tail
            (of the active segment, even when an archive was then used as source).
        valid_end_offset: Byte offset right after the last valid frame of ``source_path``.
        source_path: File the records were read from; ``None`` for a brand-new session.
        from_archive: ``True`` when the active segment held no valid frame and the
            newest valid archive was used instead (crash during rotation). The
            caller must then write a fresh ``snapshot`` via :meth:`rotate_with_snapshot`
            before appending.
        file_size_before: Size of ``source_path`` before truncation (``0`` if none).
    """

    records: list = field(default_factory=list)
    truncated: bool = False
    valid_end_offset: int = 0
    source_path: Path | None = None
    from_archive: bool = False
    file_size_before: int = 0


@dataclass
class _ScanResult:
    records: list
    valid_end_offset: int
    file_size: int
    truncated: bool
    bytes_since_snapshot: int
    events_since_snapshot: int
    last_seq: int


def _write_all(fd: int, data: bytes, fsync: bool) -> None:
    """Write every byte of ``data`` to ``fd`` then ``fsync`` (blocking; run in a worker thread)."""
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written == 0:
            raise OSError("short write: 0 bytes written")
        view = view[written:]
    if fsync:
        os.fsync(fd)


def _fsync_dir(path: Path) -> None:
    """Persist a directory entry change; no-op on Windows where directories cannot be fsynced."""
    if sys.platform == "win32":
        return
    dir_fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


class SingleSessionJsonlEngine:
    """Append/recover/rotate engine for the files of exactly one ``session_id`` under ``root``."""

    def __init__(
        self,
        root: Path,
        session_id: str,
        *,
        max_segment_bytes: int = DEFAULT_MAX_SEGMENT_BYTES,
        max_segment_events: int = DEFAULT_MAX_SEGMENT_EVENTS,
        fsync: bool = DEFAULT_FSYNC,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not isinstance(max_segment_bytes, int) or isinstance(max_segment_bytes, bool) or max_segment_bytes < 1:
            raise ValueError(f"max_segment_bytes must be a positive int, got {max_segment_bytes!r}")
        if not isinstance(max_segment_events, int) or isinstance(max_segment_events, bool) or max_segment_events < 1:
            raise ValueError(f"max_segment_events must be a positive int, got {max_segment_events!r}")
        # Validates session_id and path containment without creating files.
        self._paths: SessionFilePaths = resolve_session_files(Path(root), session_id)
        self._max_segment_bytes = max_segment_bytes
        self._max_segment_events = max_segment_events
        self._fsync = bool(fsync)
        self._clock = clock
        self._offload_encode: bool = False

        self._async_lock = asyncio.Lock()
        self._file_lock = SessionFileLock(self._paths.lock, session_id)
        self._fd: int | None = None
        self._recovered = False
        self._needs_snapshot = False
        self._broken = False
        self._next_seq = 0
        self._end_offset = 0
        self._bytes_since_snapshot = 0
        self._events_since_snapshot = 0

    @classmethod
    def _for_checkpointer(
        cls,
        root: Path,
        session_id: str,
        *,
        max_segment_bytes: int = DEFAULT_MAX_SEGMENT_BYTES,
        max_segment_events: int = DEFAULT_MAX_SEGMENT_EVENTS,
        fsync: bool = DEFAULT_FSYNC,
        clock: Callable[[], float] = time.time,
    ) -> Self:
        """Build an engine whose caller guarantees payloads are isolated before append/rotate."""
        engine = cls(
            root,
            session_id,
            max_segment_bytes=max_segment_bytes,
            max_segment_events=max_segment_events,
            fsync=fsync,
            clock=clock,
        )
        engine._offload_encode = True
        return engine

    # -- read-only properties ----------------------------------------------

    @property
    def paths(self) -> SessionFilePaths:
        return self._paths

    @property
    def session_id(self) -> str:
        return self._paths.session_id

    @property
    def next_seq(self) -> int:
        return self._next_seq

    @property
    def bytes_since_snapshot(self) -> int:
        return self._bytes_since_snapshot

    @property
    def events_since_snapshot(self) -> int:
        return self._events_since_snapshot

    @property
    def needs_snapshot(self) -> bool:
        """``True`` when recovery fell back to an archive and a snapshot must be written before appending."""
        return self._needs_snapshot

    @property
    def is_open(self) -> bool:
        return self._file_lock.held

    def should_rotate(self) -> bool:
        """Net increment since the last snapshot reached the byte OR event threshold."""
        return (
            self._bytes_since_snapshot >= self._max_segment_bytes
            or self._events_since_snapshot >= self._max_segment_events
        )

    # -- lifecycle -----------------------------------------------------------

    async def open(self) -> None:
        """Create ``root`` if needed and take the single-writer lock (idempotent).

        Raises ``SessionLockConflictError`` if another handle/process owns the session.
        """
        async with self._async_lock:
            await self._open_locked()

    async def close(self) -> None:
        """Close the data fd and release the lock. Files stay on disk; safe to call repeatedly."""
        async with self._async_lock:
            await self._run_blocking(self._close_sync)

    async def __aenter__(self) -> Self:
        await self.open()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    # -- public operations ---------------------------------------------------

    async def append(self, ns: str, entity_id: str, op: str, payload: dict) -> JsonlEnvelope:
        """Durably append one frame; ``next_seq``/counters advance only after the write succeeded.

        Raises ``ValueError`` for an invalid frame (before touching the file),
        ``SnapshotRequiredError`` after an archive-fallback recovery, and re-raises
        any I/O error with ``next_seq`` and the counters left unchanged.
        """
        async with self._async_lock:
            await self._ensure_ready_locked()
            if self._needs_snapshot:
                raise SnapshotRequiredError(
                    f"session {self.session_id!r} recovered from an archive segment; "
                    "call rotate_with_snapshot() before append()"
                )
            seq = self._next_seq
            ts = self._clock()
            if self._offload_encode:
                return await self._run_blocking(
                    self._encode_and_append_sync, seq, ts, ns, entity_id, op, payload
                )
            envelope = build_envelope(seq, ts, ns, entity_id, op, payload)
            line = encode_line(envelope)
            await self._run_blocking(self._append_sync, envelope, line)
            return envelope

    async def read_and_recover(self) -> RecoverResult:
        """Read the recovery source, truncating any torn/corrupt tail of the active segment."""
        async with self._async_lock:
            return await self._run_blocking(self._open_and_recover_sync)

    @classmethod
    async def recover_new(cls, session_id: str, factory: Callable[[], Self]) -> RecoverResult:
        """Build and recover a new, exclusively owned engine in one worker dispatch."""
        def recover() -> RecoverResult:
            emit_timing("jsonl_worker_start", session_id=session_id)
            engine = factory()
            emit_timing("jsonl_paths_ready", session_id=session_id)
            result = cls._open_and_recover_sync(engine)
            emit_timing("jsonl_worker_end", session_id=session_id, from_archive=result.from_archive)
            return result

        return await cls._run_blocking(recover)

    def _open_and_recover_sync(self) -> RecoverResult:
        """Acquire the writer lock and read the first segment in one worker dispatch."""
        if not self._file_lock.held:
            self._open_sync()
            emit_timing("jsonl_writer_lock_acquired", session_id=self.session_id)
        return self._recover_sync()

    async def rotate_with_snapshot(self, snapshot_builder: Callable[[], dict]) -> Path | None:
        """Atomically start a new active segment whose first frame is a ``snapshot``.

        ``snapshot_builder`` returns the JSON-safe baseline payload (opaque to this
        layer); it is called on the event-loop thread while the engine lock is
        held. The previous active segment is renamed to
        ``<session_id>.<UTC %Y%m%d_%H%M%S>[_N].jsonl`` and kept. Returns the
        archive path, or ``None`` when there was no non-empty active segment to
        archive (e.g. writing a snapshot right after an archive-fallback recovery).
        """
        async with self._async_lock:
            await self._ensure_ready_locked()
            payload = snapshot_builder()
            seq = self._next_seq
            ts = self._clock()
            if self._offload_encode:
                return await self._run_blocking(
                    self._encode_and_rotate_sync, seq, ts, payload
                )
            envelope = build_envelope(
                seq, ts, SNAPSHOT_NS, SNAPSHOT_ENTITY_ID, SNAPSHOT_OP, payload
            )
            line = encode_line(envelope)
            return await self._run_blocking(self._rotate_sync, envelope, line)

    # -- internals: lifecycle -------------------------------------------------

    @staticmethod
    async def _run_blocking(func: Callable, *args):
        """Run ``func`` in a worker thread and never abandon it mid-flight.

        If the awaiting task is cancelled the thread keeps running; we wait for it
        to finish before propagating so the engine lock is not released while file
        I/O (and the in-memory cursor update done inside ``func``) is still in flight.
        """
        # Submit before yielding. A synchronous callback in the next loop turn
        # must not delay the actual start of the file operation.
        future = asyncio.get_running_loop().run_in_executor(None, copy_context().run, func, *args)
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            while not future.done():
                try:
                    await asyncio.wait([future])
                except asyncio.CancelledError:
                    continue  # A second cancel must not release a live writer's lock.
            if not future.cancelled():
                future.exception()  # Retrieve any concurrent I/O failure; cancellation wins.
            raise

    async def _open_locked(self) -> None:
        if self._file_lock.held:
            return
        await self._run_blocking(self._open_sync)

    def _open_sync(self) -> None:
        try:
            self._file_lock.acquire()
        except FileNotFoundError:
            self._paths.root.mkdir(parents=True, exist_ok=True)
            self._file_lock.acquire()

    def _drop_fd_sync(self) -> None:
        fd, self._fd = self._fd, None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    def _close_sync(self) -> None:
        self._drop_fd_sync()
        self._file_lock.release()
        self._recovered = False
        self._needs_snapshot = False

    async def _ensure_ready_locked(self) -> None:
        """Make sure the lock is held and the in-memory cursor reflects the disk."""
        if self._broken:
            raise SessionEngineBrokenError(
                f"session {self.session_id!r}: active file could not be restored after an I/O failure"
            )
        if not self._recovered:
            await self._run_blocking(self._open_and_recover_sync)

    def _ensure_fd_sync(self) -> int:
        if self._fd is None:
            self._fd = os.open(self._paths.active, os.O_WRONLY | os.O_CREAT | os.O_APPEND | _O_BINARY, 0o644)
        return self._fd

    # -- internals: write ------------------------------------------------------

    def _encode_and_append_sync(
        self, seq: int, ts: float, ns: str, entity_id: str, op: str, payload: dict
    ) -> JsonlEnvelope:
        """Encode one frame and durably append it in one worker dispatch."""
        envelope = build_envelope(seq, ts, ns, entity_id, op, payload)
        line = encode_line(envelope)
        self._append_sync(envelope, line)
        return envelope

    def _encode_and_rotate_sync(self, seq: int, ts: float, payload: dict) -> Path | None:
        """Encode the leading snapshot frame and rotate the segment in one worker dispatch."""
        envelope = build_envelope(
            seq, ts, SNAPSHOT_NS, SNAPSHOT_ENTITY_ID, SNAPSHOT_OP, payload
        )
        line = encode_line(envelope)
        return self._rotate_sync(envelope, line)

    def _append_sync(self, envelope: JsonlEnvelope, line: bytes) -> None:
        """Write ``line`` and advance the cursor only on success (runs in a worker thread)."""
        try:
            _write_all(self._ensure_fd_sync(), line, self._fsync)
        except BaseException:
            # Roll the file back to the last good offset so a partial write cannot
            # poison later appends. If that fails, refuse further use.
            if not self._restore_after_failed_write_sync():
                self._broken = True
            raise
        self._next_seq = envelope.seq + 1
        self._end_offset += len(line)
        self._bytes_since_snapshot += len(line)
        self._events_since_snapshot += 1

    def _restore_after_failed_write_sync(self) -> bool:
        self._drop_fd_sync()
        try:
            if not self._paths.active.exists():
                return self._end_offset == 0
            if self._paths.active.stat().st_size == self._end_offset:
                return True
            fd = os.open(self._paths.active, os.O_RDWR | _O_BINARY, 0o600)
            try:
                os.ftruncate(fd, self._end_offset)
                if self._fsync:
                    os.fsync(fd)
            finally:
                os.close(fd)
            return True
        except OSError:
            session_logger.exception(
                "[jsonl-engine] failed to restore active file after write error: session=%s", self.session_id
            )
            return False

    # -- internals: recover -----------------------------------------------------

    def _recover_sync(self) -> RecoverResult:
        self._drop_fd_sync()
        paths = self._paths
        if paths.snapshot_tmp.exists():
            try:
                paths.snapshot_tmp.unlink()
                session_logger.warning("[jsonl-engine] removed leftover snapshot tmp: %s", paths.snapshot_tmp)
            except OSError:
                session_logger.exception("[jsonl-engine] cannot remove leftover snapshot tmp: %s", paths.snapshot_tmp)
                raise

        emit_timing("jsonl_active_scan_start", session_id=self.session_id)
        active_scan = self._scan(paths.active, truncate=True)
        emit_timing("jsonl_active_scan_end", session_id=self.session_id, truncated=active_scan.truncated)

        if active_scan.records:
            result = RecoverResult(
                records=active_scan.records,
                truncated=active_scan.truncated,
                valid_end_offset=active_scan.valid_end_offset,
                source_path=paths.active,
                from_archive=False,
                file_size_before=active_scan.file_size,
            )
            self._adopt(active_scan, needs_snapshot=False)
            return result

        truncated = active_scan.truncated
        # Active missing / empty after truncation: fall back to the newest valid archive.
        emit_timing("jsonl_archive_scan_start", session_id=self.session_id)
        for archive in reversed(paths.list_archives()):
            scan = self._scan(archive, truncate=False)
            if not scan.records:
                continue
            session_logger.warning(
                "[jsonl-engine] active segment has no valid frame, recovering from archive: session=%s archive=%s",
                self.session_id,
                archive,
            )
            result = RecoverResult(
                records=scan.records,
                truncated=truncated,
                valid_end_offset=scan.valid_end_offset,
                source_path=archive,
                from_archive=True,
                file_size_before=scan.file_size,
            )
            self._adopt(scan, needs_snapshot=True)
            # Cursor is the archive's, but the active file (if any) is now empty.
            self._end_offset = 0
            return result

        # Brand-new session (or nothing salvageable).
        self._adopt(
            _ScanResult([], 0, 0, truncated, 0, 0, -1),
            needs_snapshot=False,
        )
        return RecoverResult(truncated=truncated, source_path=None)

    def _adopt(self, scan: _ScanResult, needs_snapshot: bool) -> None:
        self._next_seq = scan.last_seq + 1
        self._end_offset = scan.valid_end_offset
        self._bytes_since_snapshot = scan.bytes_since_snapshot
        self._events_since_snapshot = scan.events_since_snapshot
        self._needs_snapshot = needs_snapshot
        self._recovered = True
        # A successful re-scan (which also truncates any bad tail) restores a known-good state.
        self._broken = False

    def _scan(self, path: Path, truncate: bool) -> _ScanResult:
        records: list = []
        valid_end = 0
        bytes_since_snapshot = 0
        events_since_snapshot = 0
        last_seq = -1
        corrupt = False
        handle = None
        try:
            with open(path, "rb") as handle:
                file_size = os.fstat(handle.fileno()).st_size
                while True:
                    raw = handle.readline()
                    if not raw:
                        break
                    envelope = decode_line(raw)
                    if envelope is None or envelope.seq <= last_seq:
                        corrupt = True
                        break
                    records.append(envelope)
                    valid_end += len(raw)
                    last_seq = envelope.seq
                    if envelope.op == SNAPSHOT_OP:
                        bytes_since_snapshot = 0
                        events_since_snapshot = 0
                    else:
                        bytes_since_snapshot += len(raw)
                        events_since_snapshot += 1
        except FileNotFoundError:
            # Only an absent active file at open time represents a new session.
            if not truncate or handle is not None:
                raise
            return _ScanResult([], 0, 0, False, 0, 0, -1)

        truncated = corrupt and valid_end < file_size
        if truncated:
            session_logger.warning(
                "[jsonl-engine] corrupt/torn tail in %s: valid_end_offset=%d file_size=%d (%s)",
                path,
                valid_end,
                file_size,
                "truncating" if truncate else "archive is read-only, ignoring tail",
            )
            if truncate:
                fd = os.open(path, os.O_RDWR | _O_BINARY, 0o600)
                try:
                    os.ftruncate(fd, valid_end)
                    if self._fsync:
                        os.fsync(fd)
                finally:
                    os.close(fd)
        return _ScanResult(
            records=records,
            valid_end_offset=valid_end,
            file_size=file_size,
            truncated=truncated and truncate,
            bytes_since_snapshot=bytes_since_snapshot,
            events_since_snapshot=events_since_snapshot,
            last_seq=last_seq,
        )

    # -- internals: rotate --------------------------------------------------------

    def _rotate_sync(self, envelope: JsonlEnvelope, snapshot_line: bytes) -> Path | None:
        paths = self._paths
        # 1. snapshot -> tmp, fsync, close. Failure here leaves the active segment untouched.
        try:
            with open(paths.snapshot_tmp, "wb") as tmp:
                tmp.write(snapshot_line)
                tmp.flush()
                if self._fsync:
                    os.fsync(tmp.fileno())
        except BaseException:
            try:
                paths.snapshot_tmp.unlink()
            except OSError:
                pass
            raise
        try:
            # 2. release the active fd first (Windows cannot rename a file with open handles).
            self._drop_fd_sync()
            # 3. archive the old active segment under a UTC short timestamp.
            archive: Path | None = None
            if paths.active.exists() and paths.active.stat().st_size > 0:
                moment = datetime.fromtimestamp(self._clock(), tz=UTC)
                archive = paths.next_archive_path(moment)
                os.rename(paths.active, archive)
            # 4. atomically install the new active segment.
            os.replace(paths.snapshot_tmp, paths.active)
            if self._fsync:
                _fsync_dir(paths.root)
            self._ensure_fd_sync()
        except BaseException:
            # The on-disk switch may be half done; force a fresh recovery on next use.
            self._drop_fd_sync()
            self._recovered = False
            raise
        # 5. switch finished: reset the per-segment cursor.
        self._next_seq = envelope.seq + 1
        self._end_offset = len(snapshot_line)
        self._bytes_since_snapshot = 0
        self._events_since_snapshot = 0
        self._needs_snapshot = False
        return archive
