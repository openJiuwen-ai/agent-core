# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Rail for detecting model anomalies: stream stalls/loops and tool-call loops."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

from pydantic import BaseModel, Field

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.llm import (
    AssistantMessage,
    BaseMessage,
    ToolMessage,
    UserMessage,
)
from openjiuwen.core.foundation.llm.utils.provider_error import is_provider_billing_error
from openjiuwen.core.foundation.llm.utils.responses_utils import ResponsesStreamInterruptedError
from openjiuwen.core.runner.callback.errors import AbortError
from openjiuwen.core.single_agent.rail.base import (
    MODEL_VISIBLE_OUTPUT_EMITTED_KEY,
    AgentCallbackContext,
)
from openjiuwen.harness.rails.base import DeepAgentRail

_STREAM_CHUNK_INSPECTORS_KEY = "_stream_chunk_inspectors"
_MODEL_ANOMALY_STATE_KEY = "_model_anomaly_detection_state"
_REPEAT_ERROR_MARKER = "LLM repeated stream output detected"
_STREAM_TIMEOUT_MARKERS = (
    "LLM stream timeout",
    "stream frame timeout",
)
# Whole-call retry backoff (seconds) before the 1st/2nd/... retry attempt.
# The last value is reused if there are more retries than entries.
_DEFAULT_BACKOFF_SECONDS = (0.5, 1.0, 2.0)
_DEFAULT_TRANSIENT_MAX_RETRIES = 3
_DEFAULT_STREAM_INTERRUPT_MAX_RETRIES = 2
_DEFAULT_TRANSIENT_BASE_DELAY_SECONDS = 2.0
_MAX_RETRY_AFTER_SECONDS = 60.0
_RETRYABLE_STATUS_CODES = frozenset({408, 409, 429})
_NON_RETRYABLE_TEXT_MARKERS = (
    "insufficient_quota",
    "out of budget",
    "quota exceeded",
    "billing",
    "invalid api key",
    "context length",
    "maximum context",
)


@dataclass(frozen=True)
class _TransientDecision:
    retryable: bool
    status_code: Optional[int] = None
    retry_after_seconds: Optional[float] = None


def _exception_chain(exc: Optional[BaseException]) -> List[BaseException]:
    chain: List[BaseException] = []
    seen: set[int] = set()
    current: Optional[BaseException] = exc
    while isinstance(current, BaseException) and id(current) not in seen:
        seen.add(id(current))
        chain.append(current)
        cause = getattr(current, "__cause__", None)
        if not isinstance(cause, BaseException):
            cause = getattr(current, "cause", None)
        if not isinstance(cause, BaseException) and not getattr(current, "__suppress_context__", False):
            context = getattr(current, "__context__", None)
            cause = context if isinstance(context, BaseException) else None
        current = cause if isinstance(cause, BaseException) else None
    return chain


def _coerce_status_code(value: Any) -> Optional[int]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
        return parsed if parsed > 0 else None
    return None


def _header_value(headers: Any, name: str) -> Optional[str]:
    if headers is None:
        return None
    wanted = name.lower()
    getter = getattr(headers, "get", None)
    if callable(getter):
        for key in (name, wanted):
            try:
                value = getter(key)
            except Exception:
                value = None
            if value not in (None, ""):
                return str(value).strip()
    items = getattr(headers, "items", None)
    if not callable(items):
        return None
    try:
        pairs = list(items())
    except Exception:
        return None
    for key, value in pairs:
        if str(key).lower() == wanted and value not in (None, ""):
            return str(value).strip()
    return None


def _headers_of(exc: BaseException) -> Any:
    headers = getattr(exc, "headers", None)
    if headers is not None:
        return headers
    response = getattr(exc, "response", None)
    if response is None:
        return None
    return getattr(response, "headers", None)


def _status_code_of(exc: BaseException) -> Optional[int]:
    for attr in ("status_code", "status"):
        code = _coerce_status_code(getattr(exc, attr, None))
        if code is not None:
            return code
    details = getattr(exc, "details", None)
    if isinstance(details, dict):
        for key in ("status_code", "provider_code"):
            code = _coerce_status_code(details.get(key))
            if code is not None:
                return code
    return None


def _parse_retry_after_seconds(headers: Any) -> Optional[float]:
    retry_after_ms = _header_value(headers, "retry-after-ms")
    if retry_after_ms is not None:
        try:
            return max(0.0, float(retry_after_ms) / 1000.0)
        except ValueError:
            pass
    retry_after = _header_value(headers, "retry-after")
    if retry_after is None:
        return None
    try:
        return max(0.0, float(retry_after))
    except ValueError:
        pass
    try:
        parsed = parsedate_to_datetime(retry_after)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if parsed is None:
        return None
    try:
        delay = parsed.timestamp() - time.time()
    except (OSError, OverflowError, ValueError):
        return None
    return max(0.0, delay)


def _client_retry_decision(chain: List[BaseException]) -> Optional[_TransientDecision]:
    """Return the retry decision a model client attached to the error, if any.

    A model client that knows more than the provider response (for example a
    model-group client that knows whether another deployment is still usable)
    sets ``details["should_retry"]`` and, optionally,
    ``details["retry_after_seconds"]``. They mean the same as the
    ``x-should-retry`` / ``retry-after`` headers and take precedence over text
    markers and status codes.
    """
    for item in chain:
        details = getattr(item, "details", None)
        if not isinstance(details, dict) or not isinstance(details.get("should_retry"), bool):
            continue
        retry_after = details.get("retry_after_seconds")
        try:
            retry_after_seconds = max(0.0, float(retry_after)) if retry_after is not None else None
        except (TypeError, ValueError):
            retry_after_seconds = None
        return _TransientDecision(
            retryable=details["should_retry"],
            status_code=_coerce_status_code(details.get("status_code")),
            retry_after_seconds=retry_after_seconds,
        )
    return None


def _classify_transient_failure(exc: Optional[BaseException]) -> _TransientDecision:
    """Classify a provider failure that is neither a repeat nor a stream timeout."""
    if exc is None:
        return _TransientDecision(retryable=False)
    chain = _exception_chain(exc)
    client_decision = _client_retry_decision(chain)
    if client_decision is not None:
        return client_decision
    if any(is_provider_billing_error(str(item), status_code=_status_code_of(item)) for item in chain):
        return _TransientDecision(retryable=False)
    message = " ".join(str(item) for item in chain).lower()
    if any(marker in message for marker in _NON_RETRYABLE_TEXT_MARKERS):
        return _TransientDecision(retryable=False)

    should_retry: Optional[str] = None
    status_code: Optional[int] = None
    retry_after_seconds: Optional[float] = None
    for item in chain:
        headers = _headers_of(item)
        if should_retry is None:
            header = _header_value(headers, "x-should-retry")
            if header is not None:
                should_retry = header.lower()
        if retry_after_seconds is None:
            retry_after_seconds = _parse_retry_after_seconds(headers)
        if status_code is None:
            status_code = _status_code_of(item)

    if should_retry == "false":
        return _TransientDecision(retryable=False, status_code=status_code)
    if retry_after_seconds is not None and retry_after_seconds > _MAX_RETRY_AFTER_SECONDS:
        return _TransientDecision(
            retryable=False,
            status_code=status_code,
            retry_after_seconds=retry_after_seconds,
        )

    if should_retry == "true":
        retryable = True
    elif status_code is None:
        retryable = True
    elif status_code in _RETRYABLE_STATUS_CODES or status_code >= 500:
        retryable = True
    else:
        retryable = False
    return _TransientDecision(
        retryable=retryable,
        status_code=status_code,
        retry_after_seconds=retry_after_seconds,
    )

_TOOL_LOOP_WARNING_TEMPLATE_CN = """\
检测到连续多轮调用了相同的工具集，且每个工具的入参也相同。
最后一轮工具调用命令如下：
---
{tool_calls}
---
最后一轮工具执行结果如下：
---
{tool_results}
---
**请跳出重复工具调用**
"""

_TOOL_LOOP_WARNING_TEMPLATE_EN = """\
Detected consecutive turns calling the same tool set with identical arguments.
Latest-round tool calls:
---
{tool_calls}
---
Latest-round tool results:
---
{tool_results}
---
**Please break out of the repeated tool calls**
"""

_TOOL_LOOP_BAILOUT_REASON_CN = "检测到模型陷入重复工具调用，已自动中止本次任务。"
_TOOL_LOOP_BAILOUT_REASON_EN = (
    "Detected that the model fell into repeated tool calls; "
    "this task has been automatically aborted."
)

_TOOL_LOOP_WARNING_TEMPLATES = {
    "cn": _TOOL_LOOP_WARNING_TEMPLATE_CN,
    "en": _TOOL_LOOP_WARNING_TEMPLATE_EN,
}

# User-facing abort copy. The English template stays identical to
# StatusCode.CONTEXT_EXECUTION_ERROR; Chinese is the localized counterpart.
# Other context-execution errors keep the global English StatusCode text.
_CONTEXT_EXECUTION_ERROR_USER_TEMPLATES = {
    "cn": "上下文执行错误，原因: {error_msg}",
    "en": StatusCode.CONTEXT_EXECUTION_ERROR.errmsg,
}

_TOOL_LOOP_BAILOUT_REASONS = {
    "cn": _TOOL_LOOP_BAILOUT_REASON_CN,
    "en": _TOOL_LOOP_BAILOUT_REASON_EN,
}

# User-facing model-call copy. English stays identical to StatusCode.MODEL_CALL_FAILED.
_MODEL_CALL_FAILED_USER_TEMPLATES = {
    "cn": "模型调用失败，原因: {error_msg}",
    "en": StatusCode.MODEL_CALL_FAILED.errmsg,
}

_REPEAT_STREAM_USER_REASONS = {
    "cn": "检测到模型重复输出，已停止重试。",
    "en": "Detected repeated model output; retries have stopped.",
}


class ToolLoopCompactConfig(BaseModel):
    """Detect and compact consecutive identical tool-call/args rounds."""

    enabled: bool = Field(
        default=False,
        description="Enable consecutive tool-loop compaction. Off by default.",
    )
    consecutive_threshold: int = Field(
        default=4,
        ge=2,
        description=(
            "Trigger compaction when this many consecutive completed tool rounds "
            "share the same tool name set and arguments (order-independent). "
            "Return values are not part of the match."
        ),
    )
    bailout_threshold: int = Field(
        default=3,
        ge=0,
        description=(
            "Raise a bail-out error when about to trigger this many loop "
            "compactions within a single agent invoke. With the default 3, "
            "at most 2 compactions occur and the 3rd hit aborts. "
            "Set to 0 to disable bail-out."
        ),
    )


@dataclass(frozen=True)
class _ToolRound:
    start: int
    end: int
    # Sorted (tool_name, canonical_args) pairs used for loop matching.
    fingerprint: Tuple[Tuple[str, str], ...]


class ModelAnomalyDetectionRail(DeepAgentRail):
    """Detect and handle selected model anomalies.

    Handles five failure modes:
      - repeated output suffixes in reasoning/content streams
      - stream frame timeout errors raised by ``Model.stream``
      - broken Responses streams (``ResponsesStreamInterruptedError``): retried up to
        ``stream_interrupt_max_retries`` times with the ``backoff_seconds`` schedule, even
        after part of the answer was shown (the agent tells callers to drop it). Its
        counter is kept per session and starts again with each model call. Cancelled
        streams and failures carrying a "don't retry" marker or a context-length message
        are not retried.
      - transient provider failures (429, 408, 409, 5xx, connection drops)
      - consecutive identical tool-call/args loops (compact or bail out)
    """

    priority = 70

    def __init__(
        self,
        *,
        max_retries: int = 2,
        repeat_min_pattern_chars: int = 2,
        repeat_max_pattern_chars: int = 64,
        repeat_min_count: int = 6,
        repeat_min_total_chars: int = 160,
        repeat_window_chars: int = 1024,
        single_char_repeat_count: int = 100,
        backoff_seconds: Optional[List[float]] = None,
        tool_loop_compact: ToolLoopCompactConfig | Dict[str, Any] | None = None,
        transient_max_retries: int = _DEFAULT_TRANSIENT_MAX_RETRIES,
        transient_base_delay_seconds: float = _DEFAULT_TRANSIENT_BASE_DELAY_SECONDS,
        stream_interrupt_max_retries: int = _DEFAULT_STREAM_INTERRUPT_MAX_RETRIES,
        ui_language: str | None = None,
    ) -> None:
        super().__init__()
        if max_retries < 0:
            raise ValueError("max_retries must be >= 0")
        if stream_interrupt_max_retries < 0:
            raise ValueError("stream_interrupt_max_retries must be >= 0")
        if transient_max_retries < 0:
            raise ValueError("transient_max_retries must be >= 0")
        if transient_base_delay_seconds < 0:
            raise ValueError("transient_base_delay_seconds must be >= 0")
        backoff = list(backoff_seconds) if backoff_seconds is not None else list(_DEFAULT_BACKOFF_SECONDS)
        if any(delay < 0 for delay in backoff):
            raise ValueError("backoff_seconds entries must be >= 0")
        if repeat_min_pattern_chars < 1:
            raise ValueError("repeat_min_pattern_chars must be >= 1")
        if repeat_max_pattern_chars < repeat_min_pattern_chars:
            raise ValueError("repeat_max_pattern_chars must be >= repeat_min_pattern_chars")
        if repeat_min_count < 2:
            raise ValueError("repeat_min_count must be >= 2")
        if repeat_min_total_chars < 1:
            raise ValueError("repeat_min_total_chars must be >= 1")
        if single_char_repeat_count < 2:
            raise ValueError("single_char_repeat_count must be >= 2")
        min_window = max(
            repeat_max_pattern_chars * repeat_min_count,
            repeat_min_total_chars,
            single_char_repeat_count,
        )
        if repeat_window_chars < min_window:
            raise ValueError(
                "repeat_window_chars is too small for the configured repetition thresholds"
            )

        self.max_retries = max_retries
        self.repeat_min_pattern_chars = repeat_min_pattern_chars
        self.repeat_max_pattern_chars = repeat_max_pattern_chars
        self.repeat_min_count = repeat_min_count
        self.repeat_min_total_chars = repeat_min_total_chars
        self.repeat_window_chars = repeat_window_chars
        self.single_char_repeat_count = single_char_repeat_count
        self.backoff_seconds = backoff
        self.transient_max_retries = transient_max_retries
        self.transient_base_delay_seconds = float(transient_base_delay_seconds)
        self.repeat_retry_count = 0
        self.stream_timeout_retry_count = 0
        self.transient_retry_count = 0
        self.stream_interrupt_max_retries = stream_interrupt_max_retries

        self._tool_loop_compact = self._normalize_tool_loop_compact_config(tool_loop_compact)
        # Per-session, per-invoke counters. Keyed by session id because the same
        # rail instance may be shared across concurrent sessions.
        self._tool_loop_compact_counts: Dict[str, int] = {}
        # Broken-stream retries of each session's current model call, keyed the same way.
        self._stream_interrupt_retry_counts: Dict[str, int] = {}
        self._ui_language = ui_language

    def set_ui_language(self, language: str | None) -> None:
        """Update the UI language used for user-facing tool-loop abort copy."""
        self._ui_language = language

    @staticmethod
    def _normalize_tool_loop_compact_config(
        config: ToolLoopCompactConfig | Dict[str, Any] | None,
    ) -> ToolLoopCompactConfig:
        if config is None:
            return ToolLoopCompactConfig()
        if isinstance(config, ToolLoopCompactConfig):
            return config
        if isinstance(config, dict):
            return ToolLoopCompactConfig(**config)
        raise TypeError(
            "tool_loop_compact must be ToolLoopCompactConfig, dict, or None, "
            f"got {type(config)!r}"
        )

    def backoff_delay(self, retry_index: int) -> float:
        """Return the sleep (seconds) before the retry at ``retry_index`` (0-based).

        Uses the configured backoff schedule, clamped to its last entry.
        """
        if not self.backoff_seconds:
            return 0.0
        return self.backoff_seconds[min(retry_index, len(self.backoff_seconds) - 1)]

    async def before_invoke(self, ctx: AgentCallbackContext) -> None:
        """Reset per-invoke anomaly counters."""
        self.repeat_retry_count = 0
        self.stream_timeout_retry_count = 0
        self.transient_retry_count = 0
        self._stream_interrupt_retry_counts.pop(self._session_key(ctx), None)
        self._reset_tool_loop_compact_counter(ctx)

    async def after_invoke(self, ctx: AgentCallbackContext) -> None:
        self._stream_interrupt_retry_counts.pop(self._session_key(ctx), None)
        self._reset_tool_loop_compact_counter(ctx)

    async def before_model_call(self, ctx: AgentCallbackContext) -> None:
        """Compact tool loops (if needed) and install a stream chunk inspector."""
        if ctx.retry_attempt == 0:
            # A new model call: its broken streams get their own retries.
            self._stream_interrupt_retry_counts.pop(self._session_key(ctx), None)
        self._maybe_compact_or_bailout_tool_loop(ctx)
        ctx.extra[_MODEL_ANOMALY_STATE_KEY] = {
            "reasoning_content": "",
            "content": "",
        }
        inspectors = ctx.extra.get(_STREAM_CHUNK_INSPECTORS_KEY)
        if not isinstance(inspectors, list):
            inspectors = []
        inspectors = [
            inspector
            for inspector in inspectors
            if getattr(inspector, "__self__", None) is not self
        ]
        inspectors.append(self.inspect_stream_chunk)
        ctx.extra[_STREAM_CHUNK_INSPECTORS_KEY] = inspectors

    async def inspect_stream_chunk(self, ctx: AgentCallbackContext, chunk: Any) -> None:
        """Inspect stream chunks for repeated suffixes."""
        state = ctx.extra.setdefault(_MODEL_ANOMALY_STATE_KEY, {})
        for field_name in ("reasoning_content", "content"):
            text = getattr(chunk, field_name, None)
            if not text:
                continue
            self._append_and_check(state, field_name, str(text), ctx)

    async def on_model_exception(self, ctx: AgentCallbackContext) -> None:
        """Retry selected model-call failures."""
        if self._is_repeat_exception(ctx.exception):
            self._request_retry_or_reset(ctx, "repeat")
            return

        if self._is_stream_timeout_exception(ctx.exception):
            self._request_retry_or_reset(ctx, "stream_timeout")
            return

        if self._is_stream_interrupted_exception(ctx.exception):
            self._request_stream_interrupt_retry(ctx)
            return

        if ctx.extra.get(MODEL_VISIBLE_OUTPUT_EMITTED_KEY):
            return

        decision = _classify_transient_failure(ctx.exception)
        if (
            not decision.retryable
            and decision.retry_after_seconds is not None
            and decision.retry_after_seconds > _MAX_RETRY_AFTER_SECONDS
        ):
            logger.warning(
                "[ModelAnomalyDetectionRail] server requested %.2fs retry delay "
                "(max %.0fs); not retrying",
                decision.retry_after_seconds,
                _MAX_RETRY_AFTER_SECONDS,
            )
            return
        if decision.retryable:
            self._request_transient_retry(ctx, decision)

    def _append_and_check(
        self,
        state: Dict[str, str],
        field_name: str,
        text: str,
        ctx: AgentCallbackContext | None = None,
    ) -> None:
        tail = (state.get(field_name, "") + text)[-self.repeat_window_chars:]
        state[field_name] = tail
        detected = self._detect_repeated_suffix(tail)
        if detected is None:
            return

        repeated_unit, repeat_count = detected
        diagnostic = (
            f"{_REPEAT_ERROR_MARKER}: field={field_name}, "
            f"unit={self._format_unit(repeated_unit)!r}, repeat_count={repeat_count}"
        )
        language = self._resolve_user_facing_language(ctx)
        raise build_error(
            StatusCode.MODEL_CALL_FAILED,
            msg=_build_model_call_failed_message(
                language, _REPEAT_STREAM_USER_REASONS[language]
            ),
            error_msg=diagnostic,
        )

    def _detect_repeated_suffix(self, text: str) -> Optional[Tuple[str, int]]:
        single_char_match = self._detect_single_char_suffix(text)
        if single_char_match is not None:
            return single_char_match

        max_unit_len = min(self.repeat_max_pattern_chars, len(text) // self.repeat_min_count)
        for unit_len in range(self.repeat_min_pattern_chars, max_unit_len + 1):
            unit = text[-unit_len:]
            if not unit.strip() or self._is_single_char_pattern(unit):
                continue

            required_count = max(
                self.repeat_min_count,
                (self.repeat_min_total_chars + unit_len - 1) // unit_len,
            )
            repeat_count = 1
            pos = len(text) - unit_len * 2
            while pos >= 0 and text[pos:pos + unit_len] == unit:
                repeat_count += 1
                pos -= unit_len

            if repeat_count >= required_count:
                return unit, repeat_count

        return None

    def _detect_single_char_suffix(self, text: str) -> Optional[Tuple[str, int]]:
        if not text:
            return None
        last_char = text[-1]
        if not last_char.strip():
            return None

        repeat_count = 1
        for index in range(len(text) - 2, -1, -1):
            if text[index] != last_char:
                break
            repeat_count += 1
            if repeat_count >= self.single_char_repeat_count:
                return last_char, repeat_count
        return None

    @staticmethod
    def _is_single_char_pattern(unit: str) -> bool:
        return len(set(unit)) == 1

    @staticmethod
    def _format_unit(unit: str, limit: int = 80) -> str:
        formatted = unit.replace("\r", "\\r").replace("\n", "\\n")
        if len(formatted) <= limit:
            return formatted
        return formatted[:limit] + "..."

    def _request_retry_or_reset(self, ctx: AgentCallbackContext, reason: str) -> None:
        if reason == "repeat":
            counter_attr = "repeat_retry_count"
            label = "repeated stream output"
        elif reason == "stream_timeout":
            counter_attr = "stream_timeout_retry_count"
            label = "stream frame timeout"
        else:
            return

        current = getattr(self, counter_attr)
        if current < self.max_retries:
            delay = self.backoff_delay(current)
            setattr(self, counter_attr, current + 1)
            logger.warning(
                "[ModelAnomalyDetectionRail] retrying model call after %s "
                "(%d/%d) after %.2fs backoff",
                label,
                current + 1,
                self.max_retries,
                delay,
            )
            ctx.request_retry(delay_seconds=delay)
        else:
            setattr(self, counter_attr, 0)

    def _request_transient_retry(
        self,
        ctx: AgentCallbackContext,
        decision: _TransientDecision,
    ) -> None:
        current = self.transient_retry_count
        if current >= self.transient_max_retries:
            self.transient_retry_count = 0
            return
        if decision.retry_after_seconds is not None:
            delay = decision.retry_after_seconds
        else:
            delay = self.transient_base_delay_seconds * (2 ** current)
        self.transient_retry_count = current + 1
        logger.warning(
            "[ModelAnomalyDetectionRail] retrying model call after transient "
            "provider failure status=%s (%d/%d) after %.2fs backoff",
            decision.status_code if decision.status_code is not None else "none",
            current + 1,
            self.transient_max_retries,
            delay,
        )
        ctx.request_retry(delay_seconds=delay)

    def _request_stream_interrupt_retry(self, ctx: AgentCallbackContext) -> None:
        """Retry a broken stream from the start, whatever it showed, up to ``stream_interrupt_max_retries``."""
        if not _classify_transient_failure(ctx.exception).retryable:
            return
        key = self._session_key(ctx)
        current = self._stream_interrupt_retry_counts.get(key, 0)
        if current >= self.stream_interrupt_max_retries:
            self._stream_interrupt_retry_counts.pop(key, None)
            return
        delay = self.backoff_delay(current)
        self._stream_interrupt_retry_counts[key] = current + 1
        logger.warning(
            "[ModelAnomalyDetectionRail] retrying model call after broken stream reason=%s "
            "(%d/%d) after %.2fs backoff",
            self._stream_interrupted_reason(ctx.exception),
            current + 1,
            self.stream_interrupt_max_retries,
            delay,
        )
        ctx.request_retry(delay_seconds=delay)

    @staticmethod
    def _stream_interrupted_reason(exc: Optional[BaseException]) -> Optional[str]:
        """The reason of a broken Responses stream in the exception chain, or None."""
        for item in _exception_chain(exc):
            if isinstance(item, ResponsesStreamInterruptedError):
                return item.reason
        return None

    def _is_stream_interrupted_exception(self, exc: Optional[BaseException]) -> bool:
        return self._stream_interrupted_reason(exc) is not None

    @staticmethod
    def _is_repeat_exception(exc: Optional[BaseException]) -> bool:
        return exc is not None and _REPEAT_ERROR_MARKER in _exception_diagnostic_text(exc)

    @staticmethod
    def _is_stream_timeout_exception(exc: Optional[BaseException]) -> bool:
        if exc is None:
            return False
        message = _exception_diagnostic_text(exc)
        return any(marker in message for marker in _STREAM_TIMEOUT_MARKERS)

    @staticmethod
    def _session_key(ctx: AgentCallbackContext) -> str:
        """The key of the per-session counters: the session id, or the session object's identity."""
        session = ctx.session
        if session is None:
            return ""
        get_session_id = getattr(session, "get_session_id", None)
        if callable(get_session_id):
            try:
                session_id = get_session_id()
            except Exception:
                session_id = None
            if session_id:
                return str(session_id)
        session_id = getattr(session, "session_id", None)
        if session_id:
            return str(session_id)
        return f"session@{id(session)}"

    def _get_tool_loop_compact_count(self, ctx: AgentCallbackContext) -> int:
        return self._tool_loop_compact_counts.get(
            self._session_key(ctx), 0
        )

    def _set_tool_loop_compact_count(
        self, ctx: AgentCallbackContext, count: int
    ) -> None:
        key = self._session_key(ctx)
        if count <= 0:
            self._tool_loop_compact_counts.pop(key, None)
        else:
            self._tool_loop_compact_counts[key] = count

    def _reset_tool_loop_compact_counter(self, ctx: AgentCallbackContext) -> None:
        self._set_tool_loop_compact_count(ctx, 0)

    def _maybe_compact_or_bailout_tool_loop(self, ctx: AgentCallbackContext) -> None:
        """Compact identical tool loops, or abort on the N-th trigger.

        Runs in ``before_model_call`` so tool results for the latest round are
        already committed to context. Matching is order-independent over
        (tool name, arguments); return values are ignored for matching but the
        latest round's calls/results are still injected into the warning.

        Raising ``AbortError`` (with a ``build_error`` cause) is required because
        plain exceptions raised inside a rail callback are swallowed by the
        callback framework; ``AbortError`` re-raises its cause across the
        ``trigger`` boundary so the underlying ``build_error`` propagates.
        """
        config = self._tool_loop_compact
        if not config.enabled:
            return

        context = ctx.context
        if context is None:
            return

        messages = list(context.get_messages())
        compact_range = _find_tool_loop_compact_range(
            messages,
            threshold=config.consecutive_threshold,
        )
        if compact_range is None:
            return

        fold_start, fold_end, rounds = compact_range
        next_count = self._get_tool_loop_compact_count(ctx) + 1
        language = self._resolve_tool_loop_warning_language(ctx)
        if config.bailout_threshold > 0 and next_count >= config.bailout_threshold:
            self._reset_tool_loop_compact_counter(ctx)
            ui_language = self._resolve_tool_loop_bailout_language(ctx)
            bailout_reason = _TOOL_LOOP_BAILOUT_REASONS.get(
                ui_language, _TOOL_LOOP_BAILOUT_REASON_CN
            )
            bailout_msg = _build_tool_loop_bailout_message(ui_language)
            logger.warning(
                "[ModelAnomalyDetectionRail] tool-loop bailout: "
                "next_compaction=%d >= threshold=%d; %s",
                next_count,
                config.bailout_threshold,
                bailout_msg,
            )
            raise AbortError(
                bailout_msg,
                cause=build_error(
                    StatusCode.CONTEXT_EXECUTION_ERROR,
                    msg=bailout_msg,
                    error_msg=bailout_reason,
                ),
            )

        latest = rounds[-1]
        tool_calls_text, tool_results_text = _collect_call_and_result_sets(
            messages[latest.start:latest.end]
        )
        warning = UserMessage(
            content=_build_tool_loop_warning_content(
                language=language,
                tool_calls=tool_calls_text,
                tool_results=tool_results_text,
            )
        )
        compacted = messages[:fold_start] + [warning] + messages[fold_end:]
        context.set_messages(compacted)
        self._set_tool_loop_compact_count(ctx, next_count)
        logger.info(
            "[ModelAnomalyDetectionRail] compacted consecutive identical tool "
            "loops: before=%d after=%d compact_count=%d",
            len(messages),
            len(compacted),
            next_count,
        )

    @staticmethod
    def _resolve_tool_loop_warning_language(ctx: AgentCallbackContext) -> str:
        agent = ctx.agent
        builder = getattr(agent, "system_prompt_builder", None) if agent is not None else None
        language = getattr(builder, "language", None) if builder is not None else None
        return _normalize_language(language)

    def _resolve_tool_loop_bailout_language(self, ctx: AgentCallbackContext) -> str:
        """User-facing abort language: UI locale first, then prompt language."""
        return self._resolve_user_facing_language(ctx)

    def _resolve_user_facing_language(self, ctx: AgentCallbackContext | None) -> str:
        """User-facing copy language: UI locale first, then prompt language."""
        if self._ui_language:
            return _normalize_language(self._ui_language)
        if ctx is None:
            return "cn"
        return self._resolve_tool_loop_warning_language(ctx)


def _find_tool_loop_compact_range(
    messages: Sequence[BaseMessage],
    *,
    threshold: int,
) -> Optional[Tuple[int, int, List[_ToolRound]]]:
    if threshold < 2:
        return None
    rounds = _collect_tool_rounds(messages)
    if len(rounds) < threshold:
        return None

    eligible: List[_ToolRound] = []
    for round_info in reversed(rounds):
        if not eligible:
            eligible.append(round_info)
            continue
        if eligible[-1].fingerprint != round_info.fingerprint:
            break
        # Only back-to-back rounds form a loop: any message between two rounds
        # (a new user input, a plain assistant reply) means the model was given
        # something new and chose the same call again — a legitimate re-check,
        # not a loop. Folding across it would also delete that input.
        if round_info.end != eligible[-1].start:
            break
        eligible.append(round_info)

    eligible.reverse()
    if len(eligible) < threshold:
        return None
    return eligible[0].start, eligible[-1].end, eligible


def _collect_tool_rounds(messages: Sequence[BaseMessage]) -> List[_ToolRound]:
    rounds: List[_ToolRound] = []
    index = 0
    total = len(messages)
    while index < total:
        message = messages[index]
        if not isinstance(message, AssistantMessage):
            index += 1
            continue

        tool_calls = getattr(message, "tool_calls", None) or []
        if not tool_calls:
            index += 1
            continue

        pending_ids = {
            str(getattr(tool_call, "id", "") or "")
            for tool_call in tool_calls
            if getattr(tool_call, "id", None)
        }
        if not pending_ids:
            index += 1
            continue

        call_by_id: Dict[str, Tuple[str, str]] = {}
        for tool_call in tool_calls:
            tool_call_id = str(getattr(tool_call, "id", "") or "")
            name = str(getattr(tool_call, "name", "") or "").strip()
            if not tool_call_id or not name:
                continue
            call_by_id[tool_call_id] = (
                name,
                _canonical_arguments_text(getattr(tool_call, "arguments", None)),
            )

        if not call_by_id:
            index += 1
            continue

        cursor = index + 1
        while cursor < total and pending_ids:
            next_message = messages[cursor]
            if not isinstance(next_message, ToolMessage):
                break
            tool_call_id = str(getattr(next_message, "tool_call_id", "") or "")
            if tool_call_id in pending_ids:
                pending_ids.discard(tool_call_id)
                cursor += 1
                continue
            break

        if pending_ids:
            # Incomplete tool round: wait until every tool_call has a result.
            index += 1
            continue

        # Match on tool name + args only; results are for the warning payload.
        fingerprint = tuple(
            sorted(
                (
                    call_by_id[tool_call_id][0],
                    call_by_id[tool_call_id][1],
                )
                for tool_call_id in call_by_id
            )
        )
        rounds.append(_ToolRound(start=index, end=cursor, fingerprint=fingerprint))
        index = cursor

    return rounds


def _collect_call_and_result_sets(
    folded_messages: Sequence[BaseMessage],
) -> Tuple[str, str]:
    """Serialize latest-round tool calls/results as structured plain-text JSON."""
    call_items: List[Dict[str, Any]] = []
    result_items: List[Dict[str, Any]] = []
    tool_name_by_id: Dict[str, str] = {}

    for message in folded_messages:
        if isinstance(message, AssistantMessage):
            for tool_call in getattr(message, "tool_calls", None) or []:
                name = str(getattr(tool_call, "name", "") or "").strip() or "(unknown)"
                tool_call_id = str(getattr(tool_call, "id", "") or "")
                if tool_call_id:
                    tool_name_by_id[tool_call_id] = name
                call_items.append({
                    "name": name,
                    "arguments": _parse_tool_arguments(getattr(tool_call, "arguments", None)),
                })
        elif isinstance(message, ToolMessage):
            content = message.content
            if not isinstance(content, str) or not content.strip():
                continue
            tool_call_id = str(getattr(message, "tool_call_id", "") or "")
            result_items.append({
                "name": tool_name_by_id.get(tool_call_id, "(unknown)"),
                "content": content.strip(),
            })

    return _dumps_json_list(call_items), _dumps_json_list(result_items)


def _build_tool_loop_warning_content(
    *,
    language: str,
    tool_calls: str,
    tool_results: str,
) -> str:
    template = _TOOL_LOOP_WARNING_TEMPLATES.get(language, _TOOL_LOOP_WARNING_TEMPLATE_CN)
    return template.format(
        tool_calls=tool_calls,
        tool_results=tool_results,
    ).strip()


def _build_tool_loop_bailout_message(language: str) -> str:
    normalized = _normalize_language(language)
    reason = _TOOL_LOOP_BAILOUT_REASONS.get(normalized, _TOOL_LOOP_BAILOUT_REASON_CN)
    template = _CONTEXT_EXECUTION_ERROR_USER_TEMPLATES.get(
        normalized, _CONTEXT_EXECUTION_ERROR_USER_TEMPLATES["cn"]
    )
    return template.format(error_msg=reason)


def _build_model_call_failed_message(language: str, reason: str) -> str:
    normalized = _normalize_language(language)
    template = _MODEL_CALL_FAILED_USER_TEMPLATES.get(
        normalized, _MODEL_CALL_FAILED_USER_TEMPLATES["cn"]
    )
    return template.format(error_msg=reason)


def _exception_diagnostic_text(exc: Optional[BaseException]) -> str:
    """Collect diagnostic text used for retry detection.

    User-facing ``str(exc)`` may already be localized, so retry matching also
    reads the StatusCode template and ``error_msg`` parameter.
    """
    parts: List[str] = []
    seen: set[int] = set()
    for item in _exception_chain(exc):
        item_id = id(item)
        if item_id in seen:
            continue
        seen.add(item_id)
        parts.append(str(item))
        template = getattr(item, "_template_message", None)
        if isinstance(template, str) and template:
            parts.append(template)
        params = getattr(item, "params", None)
        if isinstance(params, dict):
            error_msg = params.get("error_msg")
            if error_msg:
                parts.append(str(error_msg))
        message = getattr(item, "message", None)
        if isinstance(message, str) and message:
            parts.append(message)
    return "\n".join(parts)


def _parse_tool_arguments(raw: Any) -> Any:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        return raw
    text = raw.strip()
    if not text:
        return {}
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return text


def _canonical_arguments_text(raw: Any) -> str:
    parsed = _parse_tool_arguments(raw)
    try:
        return json.dumps(parsed, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        return str(parsed)


def _dumps_json_list(items: List[Dict[str, Any]]) -> str:
    if not items:
        return "[]"
    return json.dumps(items, ensure_ascii=False, indent=2)


def _normalize_language(language: str | None) -> str:
    normalized = (language or "cn").strip().lower()
    if normalized.startswith("zh") or normalized == "cn":
        return "cn"
    if normalized == "en":
        return "en"
    return "cn"


__all__ = [
    "ModelAnomalyDetectionRail",
    "ToolLoopCompactConfig",
]
