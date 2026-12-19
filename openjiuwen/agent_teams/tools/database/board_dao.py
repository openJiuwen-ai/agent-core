# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Monotonic-seq shared board DAO with atomic JSONL append and cursor replay.

Provides a lightweight, strictly additive shared message board primitive for
``openjiuwen.agent_teams``:

- Strictly monotonic per-team integer ``seq`` (eliminating millisecond-timestamp
  tie bugs and clock-skew hazards).
- Incremental JSONL persistence (append + flush + fsync) with crash-safe
  hydration that tolerates a truncated trailing line and guarantees subsequent
  appends always start on a fresh physical line.
- Integer ``last_read_seq`` cursor tracking per member for loss-free delta
  replay (``read_board(since=...)``) and targeted ``#seq`` lookup
  (``read_board(seqs=[...])``).
- Windows/Linux-safe path handling (avoids ``target.resolve() != target`` false
  positives on Windows drive casing / 8.3 short paths).
"""

from __future__ import annotations

import asyncio
import errno
import json
import os
import re
import threading
import weakref
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from openjiuwen.core.common.logging import team_logger

_REF_SEQ_RE = re.compile(r"(?<![A-Za-z0-9_])#(\d+)\b")
_NON_FSYNCABLE_ERRNOS = frozenset(e for e in (errno.EINVAL, getattr(errno, "EOPNOTSUPP", errno.EINVAL), errno.EBADF))


class BoardBudgetExceededError(RuntimeError):
    """Raised when a board reaches its configured ``max_messages`` cap."""


def _utc_iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def extract_ref_seqs(content: str) -> tuple[int, ...]:
    """Extract unique positive ``#<seq>`` citations in order of appearance."""
    if not content:
        return ()
    seen: set[int] = set()
    refs: list[int] = []
    for match in _REF_SEQ_RE.finditer(content):
        num = int(match.group(1))
        if num > 0 and num not in seen:
            seen.add(num)
            refs.append(num)
    return tuple(refs)


def _validate_jsonl_path(jsonl_path: Path, *, strict_path: bool) -> Path:
    """Validate JSONL path safely across Windows and POSIX platforms."""
    target = Path(jsonl_path)
    if strict_path:
        parent = target.parent
        parent_resolved = os.path.normcase(str(parent.resolve()))
        if target.is_symlink():
            target_resolved = os.path.normcase(str(target.resolve()))
            if not target_resolved.startswith(parent_resolved + os.sep):
                raise ValueError(f"Refusing symlink JSONL path escaping parent directory: {target}")
        if parent.is_symlink():
            grandparent_resolved = os.path.normcase(str(parent.parent.resolve()))
            if not parent_resolved.startswith(grandparent_resolved + os.sep):
                raise ValueError(f"Refusing symlink parent directory escaping root: {parent}")
    return target


@dataclass(frozen=True)
class BoardMessage:
    """Immutable monotonic-seq board message record."""

    team_id: str
    seq: int
    agent_name: str
    content: str
    channel: str = "main"
    message_type: str = "post"
    mentions: tuple[str, ...] = ()
    ref_seqs: tuple[int, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=_utc_iso_now)

    def to_dict(self) -> dict[str, Any]:
        """Serialize this board message to a JSON-compatible dictionary."""
        data = asdict(self)
        data["mentions"] = list(self.mentions)
        data["ref_seqs"] = list(self.ref_seqs)
        return data

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "BoardMessage":
        """Deserialize a ``BoardMessage`` from a dictionary."""
        return cls(
            team_id=str(raw["team_id"]),
            seq=int(raw["seq"]),
            agent_name=str(raw["agent_name"]),
            content=str(raw["content"]),
            channel=str(raw.get("channel") or "main"),
            message_type=str(raw.get("message_type") or "post"),
            mentions=tuple(str(m) for m in (raw.get("mentions") or ()) if m),
            ref_seqs=tuple(int(x) for x in (raw.get("ref_seqs") or ())),
            metadata=dict(raw.get("metadata") or {}),
            created_at=str(raw.get("created_at") or ""),
        )


@dataclass
class BoardCursor:
    """Per-member integer sequence watermark."""

    member_name: str
    last_read_seq: int = 0

    def advance(self, seq: int) -> int:
        """Monotonically advance ``last_read_seq`` to at least ``seq``."""
        val = int(seq)
        self.last_read_seq = max(self.last_read_seq, val)
        return self.last_read_seq


class BoardDao:
    """Single-writer monotonic-seq shared board with crash-safe JSONL append.

    Serializes all writes so ``seq`` is strictly contiguous (``1, 2, 3, ...``)
    under concurrent async or threaded callers.
    """

    def __init__(
        self,
        team_id: str,
        *,
        jsonl_path: Path | str | None = None,
        max_messages: int | None = None,
        max_content_chars: int | None = None,
        strict_path: bool = True,
    ) -> None:
        if not str(team_id or "").strip():
            raise ValueError("team_id must be non-empty")
        self.team_id = str(team_id).strip()
        self._strict_path = bool(strict_path)
        self._jsonl_path = (
            _validate_jsonl_path(Path(jsonl_path), strict_path=self._strict_path) if jsonl_path is not None else None
        )
        self.max_messages = int(max_messages) if max_messages is not None else None
        self.max_content_chars = max(16, int(max_content_chars)) if max_content_chars is not None else None

        self._thread_lock = threading.RLock()
        self._async_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
            weakref.WeakKeyDictionary()
        )
        self._messages: list[BoardMessage] = []
        self._cursors: dict[str, BoardCursor] = {}
        self._corrupt_lines_skipped = 0

        if self._jsonl_path is not None and self._jsonl_path.is_file():
            self._hydrate_from_jsonl()

    def _get_async_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        with self._thread_lock:
            lock = self._async_locks.get(loop)
            if lock is None:
                lock = asyncio.Lock()
                self._async_locks[loop] = lock
            return lock

    @property
    def jsonl_path(self) -> Path | None:
        """Return the configured JSONL persistence path, if any."""
        return self._jsonl_path

    @property
    def corrupt_lines_skipped(self) -> int:
        """Return the number of corrupt JSONL lines skipped during hydration."""
        return self._corrupt_lines_skipped

    def _hydrate_from_jsonl(self) -> None:
        """Hydrate messages from JSONL, tolerating a truncated trailing line."""
        if self._jsonl_path is None:
            return
        loaded: list[BoardMessage] = []
        skipped = 0
        raw_lines = self._jsonl_path.read_text(encoding="utf-8", errors="replace").splitlines()
        for idx, raw_line in enumerate(raw_lines):
            line = raw_line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
                if not isinstance(data, dict):
                    raise TypeError("JSONL entry is not an object")
                msg = BoardMessage.from_dict(data)
                if msg.team_id == self.team_id:
                    loaded.append(msg)
            except (KeyError, TypeError, ValueError) as exc:
                skipped += 1
                team_logger.warning(
                    "BoardDao(%s) skipped corrupt JSONL line %d: %s",
                    self.team_id,
                    idx + 1,
                    exc,
                )
        loaded.sort(key=lambda m: m.seq)
        # Deduplicate by seq, keeping first committed record.
        deduped: list[BoardMessage] = []
        seen_seqs: set[int] = set()
        for msg in loaded:
            if msg.seq not in seen_seqs:
                seen_seqs.add(msg.seq)
                deduped.append(msg)
        self._messages = deduped
        self._corrupt_lines_skipped = skipped

    def head_seq(self) -> int:
        """Return the highest committed sequence number (0 when empty)."""
        with self._thread_lock:
            return self._messages[-1].seq if self._messages else 0

    def message_count(self) -> int:
        """Return the total number of committed messages on this board."""
        with self._thread_lock:
            return len(self._messages)

    def get_cursor(self, member_name: str) -> int:
        """Return the last read sequence number for ``member_name``."""
        with self._thread_lock:
            cur = self._cursors.get(member_name)
            return cur.last_read_seq if cur is not None else 0

    def advance_cursor(self, member_name: str, seq: int) -> int:
        """Monotonically advance ``member_name``'s read watermark to ``seq``."""
        with self._thread_lock:
            cur = self._cursors.get(member_name)
            if cur is None:
                cur = BoardCursor(member_name=member_name, last_read_seq=0)
                self._cursors[member_name] = cur
            return cur.advance(seq)

    def unread_count(self, member_name: str, *, channel: str | None = None) -> int:
        """Count messages after ``member_name``'s cursor, optionally filtered by channel."""
        with self._thread_lock:
            since = self.get_cursor(member_name)
            return sum(1 for m in self._messages if m.seq > since and (channel is None or m.channel == channel))

    def _needs_leading_newline(self) -> bool:
        """Return True if an existing non-empty JSONL file lacks a trailing newline."""
        if self._jsonl_path is None or not self._jsonl_path.is_file():
            return False
        size = self._jsonl_path.stat().st_size
        if size <= 0:
            return False
        with self._jsonl_path.open("rb") as fh:
            fh.seek(-1, os.SEEK_END)
            return fh.read(1) != b"\n"

    def _append_jsonl_sync(self, msg: BoardMessage) -> None:
        if self._jsonl_path is None:
            return
        _validate_jsonl_path(self._jsonl_path, strict_path=self._strict_path)
        self._jsonl_path.parent.mkdir(parents=True, exist_ok=True)
        prefix = "\n" if self._needs_leading_newline() else ""
        line = prefix + json.dumps(msg.to_dict(), ensure_ascii=False, separators=(",", ":")) + "\n"
        data = line.encode("utf-8")
        # Unbuffered fd: a failed append can be truncated away without a pending buffer
        # being flushed back onto the file when the handle closes.
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0)
        fd = os.open(self._jsonl_path, flags, 0o644)
        try:
            start_size = os.fstat(fd).st_size
            try:
                written = 0
                while written < len(data):
                    written += os.write(fd, data[written:])
                try:
                    os.fsync(fd)
                except OSError as exc:
                    team_logger.error(
                        "BoardDao(%s) fsync failed for seq=%d: %s",
                        self.team_id,
                        msg.seq,
                        exc,
                    )
                    if exc.errno not in _NON_FSYNCABLE_ERRNOS:
                        raise
            except OSError:
                # The record never reaches memory, so its seq is reused by the next
                # commit; drop the bytes already handed to the OS so the file never
                # holds two records with the same seq.
                self._rollback_append(fd, start_size, msg.seq)
                raise
        finally:
            os.close(fd)

    def _rollback_append(self, fd: int, start_size: int, seq: int) -> None:
        """Truncate a failed append back to ``start_size``."""
        try:
            os.ftruncate(fd, start_size)
        except OSError as exc:
            team_logger.error(
                "BoardDao(%s) failed to roll back append for seq=%d: %s",
                self.team_id,
                seq,
                exc,
            )

    def _commit_sync(
        self,
        agent_name: str,
        content: str,
        *,
        channel: str = "main",
        message_type: str = "post",
        mentions: Sequence[str] = (),
        metadata: dict[str, Any] | None = None,
    ) -> BoardMessage:
        with self._thread_lock:
            if self.max_messages is not None and len(self._messages) >= self.max_messages:
                raise BoardBudgetExceededError(f"Board '{self.team_id}' reached max_messages={self.max_messages}")
            text = str(content or "")
            if self.max_content_chars is not None and len(text) > self.max_content_chars:
                text = text[: self.max_content_chars - 3].rstrip() + "..."

            next_seq = (self._messages[-1].seq if self._messages else 0) + 1
            norm_mentions = tuple(
                dict.fromkeys("all" if str(m).strip() == "*" else str(m).strip() for m in mentions if str(m).strip())
            )
            msg = BoardMessage(
                team_id=self.team_id,
                seq=next_seq,
                agent_name=str(agent_name),
                content=text,
                channel=str(channel or "main"),
                message_type=str(message_type or "post"),
                mentions=norm_mentions,
                ref_seqs=extract_ref_seqs(text),
                metadata=dict(metadata or {}),
            )
            self._append_jsonl_sync(msg)
            self._messages.append(msg)
            return msg

    def post_sync(
        self,
        agent_name: str,
        content: str,
        *,
        channel: str = "main",
        message_type: str = "post",
        mentions: Sequence[str] = (),
        metadata: dict[str, Any] | None = None,
    ) -> BoardMessage:
        """Synchronously append a monotonic-seq message."""
        return self._commit_sync(
            agent_name,
            content,
            channel=channel,
            message_type=message_type,
            mentions=mentions,
            metadata=metadata,
        )

    async def post(
        self,
        agent_name: str,
        content: str,
        *,
        channel: str = "main",
        message_type: str = "post",
        mentions: Sequence[str] = (),
        metadata: dict[str, Any] | None = None,
    ) -> BoardMessage:
        """Asynchronously append a strictly monotonic-seq message without blocking the loop."""
        async with self._get_async_lock():
            return await asyncio.to_thread(
                self._commit_sync,
                agent_name,
                content,
                channel=channel,
                message_type=message_type,
                mentions=mentions,
                metadata=metadata,
            )

    def read_board(
        self,
        *,
        since: int = 0,
        seqs: Sequence[int] | None = None,
        channel: str | None = None,
        message_type: str | None = None,
        limit: int = 20,
        member_name: str | None = None,
    ) -> list[BoardMessage]:
        """Loss-free cursor replay (``since``) or targeted ``#seq`` lookup (``seqs``).

        Global ``member_name`` cursor advancement occurs ONLY on unfiltered
        ``since`` delta reads (``seqs is None and channel is None and
        message_type is None``) so targeted ``seqs`` or filtered views never
        skip unread messages.
        """
        with self._thread_lock:
            result: list[BoardMessage] = []
            if seqs is not None:
                wanted = {int(s) for s in seqs}
                for msg in self._messages:
                    if msg.seq not in wanted:
                        continue
                    if channel is not None and msg.channel != channel:
                        continue
                    if message_type is not None and msg.message_type != message_type:
                        continue
                    result.append(msg)
            else:
                since_int = max(0, int(since))
                max_items = max(1, int(limit))
                for msg in self._messages:
                    if msg.seq <= since_int:
                        continue
                    if channel is not None and msg.channel != channel:
                        continue
                    if message_type is not None and msg.message_type != message_type:
                        continue
                    result.append(msg)
                    if len(result) >= max_items:
                        break
                is_unfiltered = channel is None and message_type is None
                if member_name and result and is_unfiltered:
                    self.advance_cursor(member_name, result[-1].seq)

            return result


__all__ = [
    "BoardBudgetExceededError",
    "BoardCursor",
    "BoardDao",
    "BoardMessage",
    "extract_ref_seqs",
]
