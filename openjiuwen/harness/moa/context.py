# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Additive, snapshot-bound reference-context construction contracts."""

from __future__ import annotations

from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
import hashlib
import logging
import math
import re
from types import MappingProxyType
from typing import Any, Literal, Protocol

from openjiuwen.core.common.logging import agent_logger
from openjiuwen.core.common.logging.events import EventStatus
from openjiuwen.core.foundation.llm.schema.message import BaseMessage

_logger = logging.getLogger(__name__)

_COUNT_FIELDS = frozenset({
    "context_window", "output_reserve", "input_budget", "input_count_before", "input_count_after",
    "dropped_groups", "dropped_messages", "omitted_tool_chars", "pinned_count", "orphan_calls",
    "orphan_results", "previewed_tool_results", "non_text_parts",
})
_FLAG_FIELDS = frozenset({"count_estimated", "pinned_retained"})
_TAG_FIELDS = frozenset({"window_source", "count_source", "count_scope", "policy", "policy_version", "reason"})
_TAG_PATTERN = re.compile(r"[A-Za-z0-9_.:/+-]{1,120}\Z")
_current_reference_context: ContextVar[Mapping[str, Any] | None] = ContextVar(
    "current_moa_reference_context", default=None,
)


@dataclass(frozen=True)
class ReferenceContextSnapshot:
    """Detached eligible history and task identity captured before consultation.

    Origin and target are logical checkpoint keys, not live context handles.
    Core gives each builder independent deep copies of the nested messages.
    """

    snapshot_id: str
    messages: tuple[BaseMessage, ...]
    user_input: str
    question: str | None
    epoch: int
    origin: tuple[object, int] | None
    target: tuple[object, int] | None
    invoke_id: str
    reference_index: int = 1
    input_message_id: str | None = None
    delivery: Literal["automatic", "tool"] = "automatic"


@dataclass(frozen=True)
class ReferenceContextBuildResult:
    """One model's request and optional content-free budget diagnostics."""

    messages: tuple[BaseMessage, ...]
    metadata: dict[str, Any] = field(default_factory=dict)


class ReferenceContextError(Exception):
    """Skip one reference using a stable reason and safe diagnostic fields."""

    def __init__(self, reason: str, metadata: Mapping[str, Any] | None = None) -> None:
        from openjiuwen.harness.moa.verifier.redaction import redact

        self.reason = (
            reason if isinstance(reason, str) and _TAG_PATTERN.fullmatch(reason) and redact(reason) == reason
            else "context_build_failed"
        )
        self.metadata = dict(metadata or {})
        super().__init__(self.reason)


class ReferenceContextBuilder(Protocol):
    """Build against each reference's own model, without reading live history."""

    @property
    def cache_key(self) -> str:
        """Stable strategy/version/budget identity, excluding credentials."""
        ...

    async def build(self, snapshot: ReferenceContextSnapshot, model: Any) -> ReferenceContextBuildResult:
        """Return an independent request or raise ReferenceContextError."""
        ...


def get_current_reference_context() -> Mapping[str, Any] | None:
    """Read only IDs and safe budget diagnostics inside a reference invocation."""
    return _current_reference_context.get()


def _safe_metadata(metadata: Mapping[str, Any]) -> dict[str, Any]:
    from openjiuwen.harness.moa.verifier.redaction import redact

    if not isinstance(metadata, Mapping):
        raise ReferenceContextError("invalid_context_metadata")
    safe = {}
    for name, value in metadata.items():
        if value is None:
            continue
        if name in _COUNT_FIELDS:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ReferenceContextError("invalid_context_metadata")
            try:
                valid = math.isfinite(value)
            except OverflowError:
                valid = False
            if not valid:
                raise ReferenceContextError("invalid_context_metadata")
            if name != "input_budget" and value < 0:
                raise ReferenceContextError("invalid_context_metadata")
            if name in {"context_window", "output_reserve"} and value == 0:
                raise ReferenceContextError("invalid_context_metadata")
            safe[name] = value
        elif name in _FLAG_FIELDS:
            if not isinstance(value, bool):
                raise ReferenceContextError("invalid_context_metadata")
            safe[name] = value
        elif name in _TAG_FIELDS and isinstance(value, str):
            cleaned = redact(value)
            if _TAG_PATTERN.fullmatch(cleaned):
                safe[name] = cleaned
    return safe


def _context_info(
    snapshot: ReferenceContextSnapshot, metadata: Mapping[str, Any], policy_key: str,
) -> Mapping[str, Any]:
    info = _safe_metadata(metadata)
    info.update({
        "snapshot_id": snapshot.snapshot_id, "invoke_id": snapshot.invoke_id,
        "epoch": snapshot.epoch, "reference_index": snapshot.reference_index,
        "delivery": snapshot.delivery, "question_present": snapshot.question is not None,
        "origin_checkpoint": snapshot.origin[1] if snapshot.origin is not None else None,
        "target_checkpoint": snapshot.target[1] if snapshot.target is not None else None,
        "policy_id": hashlib.sha256(policy_key.encode()).hexdigest(),
    })
    return MappingProxyType(info)


def _record_context(info: Mapping[str, Any], reason: str | None = None) -> None:
    try:
        metadata = dict(info)
        metadata.update({"stage": "input_context", "reason": reason or info.get("reason", "built")})
        agent_logger.info(
            "MoA reference context", event_type="moa_reference_context",
            status=EventStatus.FAILURE if reason else EventStatus.SUCCESS, metadata=metadata,
        )
    except Exception as error:
        _logger.debug("MoA reference context observation failed: error_type=%s", type(error).__name__)


def _validate_result(result: Any) -> tuple[list[BaseMessage], dict[str, Any]]:
    if not isinstance(result, ReferenceContextBuildResult):
        raise ReferenceContextError("invalid_builder_result")
    if not isinstance(result.messages, (tuple, list)) or not result.messages:
        raise ReferenceContextError("invalid_reference_messages")
    if not all(isinstance(message, BaseMessage) for message in result.messages):
        raise ReferenceContextError("invalid_reference_messages")
    metadata = _safe_metadata(result.metadata)
    budget = metadata.get("input_budget")
    if budget is not None and budget <= 0:
        raise ReferenceContextError("input_budget_nonpositive", metadata)
    count = metadata.get("input_count_after")
    if budget is not None and count is not None and count > budget:
        raise ReferenceContextError("context_budget_exceeded", metadata)
    return list(result.messages), metadata
