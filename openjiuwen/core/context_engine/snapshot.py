# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Cross-turn persistence of compacted context snapshots with prefix digest guards.

Stateless and multi-worker agent hosts often rebuild a fresh :class:`ContextEngine`
every turn from persisted ``session_history``, causing previous compaction and
offload work to be recomputed and discarded.  This module captures a compacted
context as a *derived cache* alongside a lightweight :class:`SnapshotWatermark`.

``session_history`` remains the single source of truth.  Every restore verifies
revision, engine version, covered message count, and a domain-separated SHA-256
prefix digest over canonicalized history fields before trusting the snapshot;
any rewrite, truncation, or version upgrade deterministically triggers a clean
fallback rebuild instead of feeding misaligned context to the model.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, TypeAlias

from pydantic import BaseModel

import openjiuwen

SNAPSHOT_SCHEMA = "openjiuwen.context-snapshot.v1"

# Domain separators keep prefix digests and single-message digests from ever
# colliding, even for a single-message prefix.
_PREFIX_DIGEST_DOMAIN = b"openjiuwen.context-snapshot.prefix/v1\x1e"
_MESSAGE_DIGEST_DOMAIN = b"openjiuwen.context-snapshot.message/v1\x1e"

# Canonical fields defining a persisted message's identity. Extra provider or
# runtime keys are ignored so digests remain stable across minor writer updates.
_MESSAGE_FIELDS = ("role", "content", "tool_calls", "tool_call_id", "name", "reasoning_content")
_MESSAGE_FIELD_SET = frozenset(_MESSAGE_FIELDS)
_OFFLOAD_RECENCY_KEYS = ("seq", "updated_at", "timestamp", "created_at", "turn")

MAX_OFFLOAD_INDEX_ENTRIES = 2_000
MAX_COMPACTION_RECORDS = 20

MessageLike: TypeAlias = Mapping[str, Any] | BaseModel


class _UnsupportedMessageError(TypeError):
    """Raised when an item in session history is neither a Mapping nor a BaseModel."""


def _coerce_message_mapping(message: MessageLike, *, canonical_only: bool = False) -> Mapping[str, Any]:
    """Convert a dict or Pydantic BaseMessage into a plain mapping, failing closed on unknown types."""
    if isinstance(message, Mapping):
        return message
    model_dump = getattr(message, "model_dump", None)
    if callable(model_dump) and not isinstance(message, type):
        try:
            if canonical_only:
                try:
                    dumped = model_dump(mode="json", include=_MESSAGE_FIELD_SET)
                except TypeError:
                    dumped = model_dump(mode="json")
            else:
                dumped = model_dump(mode="json")
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Unserializable message model: {exc}") from exc
        if isinstance(dumped, Mapping):
            return dumped
    raise _UnsupportedMessageError(f"Unsupported message type for context snapshot: {type(message).__name__}")


@dataclass(frozen=True)
class SnapshotWatermark:
    """Compact integrity anchor stored inside fast-path session metadata."""

    revision: int
    covered_count: int
    covered_digest: str
    engine_version: str = field(default_factory=lambda: openjiuwen.__version__)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the watermark to a JSON-compatible dictionary."""
        return {
            "revision": self.revision,
            "covered_count": self.covered_count,
            "covered_digest": self.covered_digest,
            "engine_version": self.engine_version,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any] | None) -> SnapshotWatermark | None:
        """Parse a watermark mapping, returning ``None`` on malformed input."""
        if not isinstance(value, Mapping):
            return None
        try:
            return cls(
                revision=int(value["revision"]),
                covered_count=int(value["covered_count"]),
                covered_digest=str(value["covered_digest"]),
                engine_version=str(value["engine_version"]),
            )
        except (KeyError, TypeError, ValueError):
            return None


@dataclass(frozen=True)
class SnapshotCommitPolicy:
    """Inputs required to evaluate optimistic-concurrency snapshot commit safety."""

    candidate_covered_count: int
    final_history_length: int
    current_revision: int
    revision_at_turn_start: int
    restored_from_snapshot: bool = False
    restored_covered_count: int = 0
    restored_prefix_unchanged: bool = True


@dataclass
class ContextSnapshot:
    """Persisted compacted context cache paired with verification metadata."""

    revision: int
    covered_count: int
    covered_digest: str
    engine_version: str = field(default_factory=lambda: openjiuwen.__version__)
    messages: list[dict[str, Any]] = field(default_factory=list)
    offload_index: dict[str, Any] = field(default_factory=dict)
    summarized_turns: dict[str, Any] = field(default_factory=dict)
    usage: dict[str, Any] = field(default_factory=dict)
    compactions: list[dict[str, Any]] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    token_ratio: float | None = None
    auto_compact_paused: bool = False
    context_id: str = "default_context_id"

    def watermark(self) -> SnapshotWatermark:
        """Derive the lightweight watermark corresponding to this snapshot."""
        return SnapshotWatermark(
            revision=self.revision,
            covered_count=self.covered_count,
            covered_digest=self.covered_digest,
            engine_version=self.engine_version,
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize the snapshot payload with an explicit schema tag."""
        return {
            "schema": SNAPSHOT_SCHEMA,
            "revision": self.revision,
            "engine_version": self.engine_version,
            "context_id": self.context_id,
            "covered_count": self.covered_count,
            "covered_digest": self.covered_digest,
            "messages": self.messages,
            "offload_index": self.offload_index,
            "summarized_turns": self.summarized_turns,
            "usage": self.usage,
            "token_ratio": self.token_ratio,
            "metadata": self.metadata,
            "compactions": self.compactions,
            "auto_compact_paused": self.auto_compact_paused,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any] | None) -> ContextSnapshot | None:
        """Deserialize a snapshot payload, rejecting unknown schemas or corrupt fields."""
        if not isinstance(value, Mapping) or value.get("schema") != SNAPSHOT_SCHEMA:
            return None
        try:
            raw_ratio = value.get("token_ratio")
            token_ratio = float(raw_ratio) if raw_ratio is not None else None
            return cls(
                revision=int(value["revision"]),
                covered_count=int(value["covered_count"]),
                covered_digest=str(value["covered_digest"]),
                engine_version=str(value["engine_version"]),
                messages=list(value.get("messages") or []),
                offload_index=dict(value.get("offload_index") or {}),
                summarized_turns=dict(value.get("summarized_turns") or {}),
                usage=dict(value.get("usage") or {}),
                compactions=list(value.get("compactions") or []),
                metadata=dict(value.get("metadata") or {}),
                token_ratio=token_ratio,
                auto_compact_paused=bool(value.get("auto_compact_paused", False)),
                context_id=str(value.get("context_id") or "default_context_id"),
            )
        except (KeyError, TypeError, ValueError):
            return None


def _dump_canonical_json(payload: Any) -> bytes:
    try:
        return json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Message payload contains non-JSON-serializable value: {exc}") from exc


def normalize_message(message: MessageLike) -> dict[str, Any]:
    """Reduce a message mapping or BaseMessage to canonical identity fields."""
    mapping = _coerce_message_mapping(message, canonical_only=True)
    return {key: mapping[key] for key in _MESSAGE_FIELDS if mapping.get(key) is not None}


def prefix_digest(history: Sequence[MessageLike], count: int) -> str:
    """Compute a domain-separated SHA-256 digest of the first ``count`` messages."""
    bounded = max(0, min(int(count), len(history)))
    normalized = [normalize_message(item) for item in history[:bounded]]
    blob = _dump_canonical_json(normalized)
    return "sha256:" + hashlib.sha256(_PREFIX_DIGEST_DOMAIN + blob).hexdigest()


def message_digest(message: MessageLike) -> str:
    """Compute a domain-separated SHA-256 digest for a single recalled message."""
    blob = _dump_canonical_json(normalize_message(message))
    return "sha256:" + hashlib.sha256(_MESSAGE_DIGEST_DOMAIN + blob).hexdigest()


def user_turn_starts(history: Sequence[MessageLike]) -> list[int]:
    """Return 0-based indices where each logical user turn begins.

    Consecutive ``user`` messages are grouped into a single logical turn so
    turn-based recall aligns with dialogue round numbering.
    """
    starts: list[int] = []
    previous_role: Any = None
    for index, item in enumerate(history):
        role = _coerce_message_mapping(item).get("role")
        if role == "user" and previous_role != "user":
            starts.append(index)
        previous_role = role
    return starts


def turn_number_for_index(history: Sequence[MessageLike], index: int) -> int | None:
    """Return the 1-based logical user turn containing ``index``, or ``None``."""
    if index < 0 or index >= len(history):
        return None
    starts = user_turn_starts(history)
    number: int | None = None
    for ordinal, start in enumerate(starts, start=1):
        if start <= index:
            number = ordinal
        else:
            break
    return number


def summarized_turn_range(
    history: Sequence[MessageLike],
    covered_count: int,
) -> dict[str, int] | None:
    """Return ``{"from": 1, "to": N}`` covered by ``covered_count`` messages, or ``None``."""
    result: dict[str, int] | None = None
    if covered_count > 0 and history:
        last_index = min(covered_count, len(history)) - 1
        last_turn = turn_number_for_index(history, last_index)
        if last_turn is not None:
            result = {"from": 1, "to": last_turn}
    return result


def slice_turn(history: Sequence[MessageLike], turn: int) -> list[dict[str, Any]]:
    """Extract all messages belonging to 1-based ``turn`` as plain dictionaries."""
    starts = user_turn_starts(history)
    if turn < 1 or turn > len(starts):
        return []
    begin = starts[turn - 1]
    end = starts[turn] if turn < len(starts) else len(history)
    return [dict(_coerce_message_mapping(item)) for item in history[begin:end]]


def verify_snapshot(
    snapshot: ContextSnapshot,
    watermark: SnapshotWatermark | None,
    history: Sequence[MessageLike],
    *,
    engine_version: str | None = None,
    context_id: str | None = None,
) -> tuple[bool, str]:
    """Verify whether ``snapshot`` safely aligns with ``watermark`` and ``history``.

    Returns ``(True, "")`` on match, or ``(False, reason)`` with an explicit
    diagnostic code suitable for structured fallback logs.
    """
    expected_version = openjiuwen.__version__ if engine_version is None else engine_version
    reason = ""
    if watermark is None:
        reason = "missing_watermark"
    elif context_id is not None and snapshot.context_id != context_id:
        reason = "context_id_mismatch"
    elif snapshot.revision != watermark.revision:
        reason = "revision_mismatch"
    elif snapshot.engine_version != expected_version or watermark.engine_version != expected_version:
        reason = "engine_version_mismatch"
    elif snapshot.covered_count != watermark.covered_count:
        reason = "covered_count_mismatch"
    elif snapshot.covered_count < 0 or snapshot.covered_count > len(history):
        reason = "history_shorter_than_snapshot"
    else:
        try:
            current_digest = prefix_digest(history, snapshot.covered_count)
        except _UnsupportedMessageError:
            reason = "unsupported_message_type"
        except (TypeError, ValueError):
            reason = "unserializable_message"
        else:
            if snapshot.covered_digest != current_digest or watermark.covered_digest != current_digest:
                reason = "digest_mismatch"
    return reason == "", reason


def can_commit_snapshot(policy: SnapshotCommitPolicy) -> tuple[bool, str]:
    """Decide whether a candidate compacted snapshot may be committed after a turn."""
    reason = ""
    if policy.current_revision != policy.revision_at_turn_start:
        reason = "concurrent_commit"
    elif policy.restored_from_snapshot and policy.restored_covered_count > 0 and not policy.restored_prefix_unchanged:
        reason = "restored_prefix_rewritten"
    elif policy.candidate_covered_count != policy.final_history_length:
        reason = "candidate_does_not_cover_history"
    return reason == "", reason


def _offload_entry_recency(value: Any) -> float | None:
    if not isinstance(value, Mapping):
        return None
    for key in _OFFLOAD_RECENCY_KEYS:
        raw = value.get(key)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return float(raw)
    return None


def trim_offload_index(
    index: Mapping[str, Any],
    *,
    max_entries: int = MAX_OFFLOAD_INDEX_ENTRIES,
) -> dict[str, Any]:
    """Retain the newest offload handles up to ``max_entries``, dropping oldest first.

    When entry payloads carry a numeric recency field (``seq``, ``updated_at``,
    ``timestamp``, ``created_at``, or ``turn``), entries are ordered by recency
    with insertion order as a deterministic tie-breaker; otherwise insertion
    order is used.
    """
    limit = max(0, int(max_entries))
    if limit == 0:
        return {}
    items = list(index.items())
    if len(items) <= limit:
        return dict(items)
    recencies = [_offload_entry_recency(val) for _, val in items]
    if all(score is not None for score in recencies):
        ranked = sorted(
            enumerate(items),
            key=lambda pair: (recencies[pair[0]] or 0.0, pair[0]),
        )
        return dict(item for _, item in ranked[-limit:])
    return dict(items[-limit:])


def trim_compactions(
    records: Iterable[Mapping[str, Any]],
    *,
    max_records: int = MAX_COMPACTION_RECORDS,
) -> list[dict[str, Any]]:
    """Retain only the most recent ``max_records`` compaction audit entries."""
    limit = max(0, int(max_records))
    if limit == 0:
        return []
    items = [dict(record) for record in records]
    return items[-limit:]


__all__ = [
    "MAX_COMPACTION_RECORDS",
    "MAX_OFFLOAD_INDEX_ENTRIES",
    "SNAPSHOT_SCHEMA",
    "ContextSnapshot",
    "SnapshotCommitPolicy",
    "SnapshotWatermark",
    "normalize_message",
    "message_digest",
    "prefix_digest",
    "verify_snapshot",
    "can_commit_snapshot",
    "user_turn_starts",
    "turn_number_for_index",
    "summarized_turn_range",
    "slice_turn",
    "trim_offload_index",
    "trim_compactions",
]
