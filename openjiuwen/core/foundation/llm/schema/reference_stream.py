# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Explicit, content-free observation contract for reference-only transport."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
import math
from types import MappingProxyType
from typing import Literal

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import FrameworkError, build_error


def _valid_wait_number(value: object, *, allow_zero: bool = False) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if value < 0 or not allow_zero and value == 0:
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


@dataclass(frozen=True)
class ReferenceStreamEvent:
    """One bounded observation; never contains SDK objects or generated content."""

    event: str
    elapsed_seconds: float
    logical_api: str = "invoke"
    provider_transport: str = "stream"
    first_output_timeout: float | None = None
    idle_timeout: float | None = None
    timeout_kind: str | None = None
    timeout_source: str | None = None
    timeout_budget_seconds: float | None = None
    timeout_waited_seconds: float | None = None
    sdk_event_type: str | None = None
    sdk_event_count: int = 0
    meaningful_event_count: int = 0
    text_delta_count: int = 0
    reasoning_delta_count: int = 0
    text_length: int = 0
    reasoning_length: int = 0
    tool_block_count: int = 0
    first_sdk_event_seconds: float | None = None
    first_meaningful_seconds: float | None = None
    first_reasoning_seconds: float | None = None
    first_text_seconds: float | None = None
    last_progress_seconds: float | None = None
    response_opened: bool = False
    message_stop_received: bool = False
    response_complete_seen: bool = False
    stop_reason: str | None = None
    usage: Mapping[str, int] = field(default_factory=dict)
    usage_fields: tuple[str, ...] = ()
    usage_is_partial: bool = True
    http_status: int | None = None
    response_id: str | None = None
    response_model: str | None = None
    request_id: str | None = None
    error_type: str | None = None
    failure_phase: str | None = None
    provider_error_code: str | None = None
    close_completed: bool = False
    close_error_type: str | None = None
    ping_observable: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "usage", MappingProxyType(dict(self.usage)))


@dataclass(frozen=True)
class ReferenceStreamContract:
    """Opt in to one native reference stream while retaining invoke semantics.

    The synchronous observer must only update in-memory state. It must not
    perform I/O or trigger global callbacks. Observer failures are isolated.
    Cleanup has its own bounded grace, never a renewed generation budget.
    """

    observer: Callable[[ReferenceStreamEvent], None] | None = None
    cleanup_timeout: float = 5.0
    first_output_timeout: float | None = field(default=None, kw_only=True)
    idle_timeout: float | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        value = self.cleanup_timeout
        if not _valid_wait_number(value) or value > 5:
            raise build_error(StatusCode.MODEL_CALL_FAILED, error_msg="Invalid reference stream contract")
        if self.observer is not None and not callable(self.observer):
            raise build_error(StatusCode.MODEL_CALL_FAILED, error_msg="Invalid reference stream contract")
        for timeout in (self.first_output_timeout, self.idle_timeout):
            if timeout is None:
                continue
            if not _valid_wait_number(timeout):
                raise build_error(StatusCode.MODEL_CALL_FAILED, error_msg="Invalid reference stream watchdog timeout")


class ReferenceStreamTimeoutError(FrameworkError):
    """Reference-only meaningful-output wait expired, without retaining content."""

    source = "reference_watchdog"
    retryable = True
    response_complete_seen = False

    def __init__(
        self, kind: Literal["first_output", "idle"], *, budget_seconds: float, waited_seconds: float,
    ) -> None:
        if not isinstance(kind, str) or kind not in {"first_output", "idle"}:
            raise build_error(StatusCode.MODEL_CALL_FAILED, error_msg="Invalid reference stream watchdog kind")
        if not _valid_wait_number(budget_seconds) or not _valid_wait_number(waited_seconds, allow_zero=True):
            raise build_error(StatusCode.MODEL_CALL_FAILED, error_msg="Invalid reference stream watchdog kind")
        self.kind = kind
        self.budget_seconds = budget_seconds
        self.waited_seconds = waited_seconds
        super().__init__(
            StatusCode.MODEL_CALL_FAILED,
            error_msg=f"Reference stream {kind} wait exceeded {budget_seconds:g} seconds",
            details={"kind": kind, "source": self.source, "budget_seconds": budget_seconds,
                     "waited_seconds": waited_seconds},
        )


class IncompleteReferenceStreamError(FrameworkError):
    """A fixed protocol reason, with no partial content or provider payload."""

    def __init__(self, reason: str, *, response_opened: bool = False, message_stop_received: bool = False) -> None:
        if reason not in {
            "empty_stream", "missing_message_stop", "missing_stop_reason", "invalid_stop_reason",
            "invalid_stop_message", "invalid_usage_format", "unsupported_response_content_type",
        }:
            reason = "invalid_stream_protocol"
        self.reason = reason
        self.response_opened = response_opened
        self.message_stop_received = message_stop_received
        self.response_complete_seen = False
        self.retryable = reason in {"empty_stream", "missing_message_stop"}
        super().__init__(StatusCode.MODEL_CALL_FAILED, error_msg=f"Incomplete reference stream: {reason}")
