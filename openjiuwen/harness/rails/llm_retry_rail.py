# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Rail for retrying stalled or looping LLM streams and transient invoke failures."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.llm.timeout import STREAM_TIMEOUT_STAGES, first_chunk_deadline_reached
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
from openjiuwen.harness.rails.base import DeepAgentRail

_STREAM_CHUNK_INSPECTORS_KEY = "_stream_chunk_inspectors"
_LLM_RETRY_STATE_KEY = "_llm_retry_state"
_REPEAT_ERROR_MARKER = "LLM repeated stream output detected"
_STREAM_TIMEOUT_MARKERS = (
    "LLM stream timeout",
    "stream frame timeout",
)
_TRANSIENT_TYPE_MARKERS = (
    "apiconnectionerror",
    "connecterror",
    "connecttimeout",
    "readtimeout",
    "apitimeouterror",
    "timeoutexception",
    "remotedisconnected",
    "connectionreseterror",
    "brokenpipeerror",
    # 流式响应中途对端断连（httpx/httpcore RemoteProtocolError）。注意只收
    # "remote" 前缀的完整类型名，不收裸 "protocolerror"——h11 LocalProtocolError
    # （本地构造的畸形请求）是确定性错误，不能进重试。
    "remoteprotocolerror",
)
_TRANSIENT_MESSAGE_MARKERS = (
    "connection error",
    "connection reset",
    "connection refused",
    "request timed out",
    "read timeout",
    "connect timeout",
    "timed out while awaiting",
    # MaaS 网关/模型实例把长思考流的 chunked 响应中途掐断时的 httpx 固定措辞。
    # 此前两类标记都不命中，整轮任务不做任何重试直接终态中止
    # （OA.05000010，2026-12-16）。
    "peer closed connection",
    "incomplete chunked read",
)
_NON_RETRYABLE_MESSAGE_MARKERS = (
    "too many requests",
    "error code: 429",
    "rate limit",
    "invalid api key",
    "authentication",
    "unauthorized",
    "maximum context length",
    "context length",
    "prompt is too long",
    "maximum input length",
)
# Whole-call retry backoff (seconds) before the 1st/2nd/... retry attempt.
# The last value is reused if there are more retries than entries.
_DEFAULT_BACKOFF_SECONDS = (0.5, 1.0, 2.0)


class LLMRetryRail(DeepAgentRail):
    """Retry selected model-call failures.

    The rail handles three model-call failure modes:
      - repeated output suffixes in reasoning/content streams
      - stream frame timeout errors raised by ``Model.stream``
      - transient invoke transport/timeouts (connection errors, read timeouts)

    Repetition detection is provider-agnostic. It only keeps a bounded tail of
    text and checks whether that tail ends with a short snippet repeated many
    times, so the cost is independent of the full response length.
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
            retry_transient_invoke_errors: bool = True,
    ) -> None:
        super().__init__()
        if max_retries < 0:
            raise ValueError("max_retries must be >= 0")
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
        min_window = max(repeat_max_pattern_chars * repeat_min_count, repeat_min_total_chars, single_char_repeat_count)
        if repeat_window_chars < min_window:
            raise ValueError("repeat_window_chars is too small for the configured repetition thresholds")

        self.max_retries = max_retries
        self.repeat_min_pattern_chars = repeat_min_pattern_chars
        self.repeat_max_pattern_chars = repeat_max_pattern_chars
        self.repeat_min_count = repeat_min_count
        self.repeat_min_total_chars = repeat_min_total_chars
        self.repeat_window_chars = repeat_window_chars
        self.single_char_repeat_count = single_char_repeat_count
        self.backoff_seconds = backoff
        self.retry_transient_invoke_errors = retry_transient_invoke_errors
        self.repeat_retry_count = 0
        self.stream_timeout_retry_count = 0
        self.transient_invoke_retry_count = 0

    def backoff_delay(self, retry_index: int) -> float:
        """Return the sleep (seconds) before the retry at ``retry_index`` (0-based).

        Uses the configured backoff schedule, clamped to its last entry.
        """
        if not self.backoff_seconds:
            return 0.0
        return self.backoff_seconds[min(retry_index, len(self.backoff_seconds) - 1)]

    def _reset_retry_counters(self) -> None:
        self.repeat_retry_count = 0
        self.stream_timeout_retry_count = 0
        self.transient_invoke_retry_count = 0

    async def before_invoke(self, ctx: AgentCallbackContext) -> None:
        """Reset retry counters at the start of each agent invocation."""
        self._reset_retry_counters()

    async def after_model_call(self, ctx: AgentCallbackContext) -> None:
        """Budgets cover consecutive failures, so a completed model call clears them."""
        await super().after_model_call(ctx)
        if ctx.exception is None:
            self._reset_retry_counters()

    async def before_model_call(self, ctx: AgentCallbackContext) -> None:
        """Install a per-model-call stream chunk inspector."""
        ctx.extra[_LLM_RETRY_STATE_KEY] = {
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
        """Inspect reasoning/content chunks for repeated suffixes."""
        state = ctx.extra.setdefault(_LLM_RETRY_STATE_KEY, {})
        for field_name in ("reasoning_content", "content"):
            text = getattr(chunk, field_name, None)
            if not text:
                continue
            self._append_and_check(state, field_name, str(text))

    async def on_model_exception(self, ctx: AgentCallbackContext) -> None:
        """Retry only LLM retry rail model-call failures."""
        if self._is_repeat_exception(ctx.exception):
            self._request_retry_or_reset(ctx, "repeat")
            return

        if self._is_stream_timeout_exception(ctx.exception):
            details = getattr(ctx.exception, "details", None)
            if isinstance(details, dict):
                details["retry_count"] = self.stream_timeout_retry_count
                if first_chunk_deadline_reached(details):
                    # Model.stream has already waited the full first-frame deadline.
                    self.stream_timeout_retry_count = 0
                    return
            self._request_retry_or_reset(ctx, "stream_timeout")
            return

        if self.retry_transient_invoke_errors and self._is_transient_invoke_exception(ctx.exception):
            self._request_retry_or_reset(ctx, "transient_invoke")

    def _append_and_check(self, state: Dict[str, str], field_name: str, text: str) -> None:
        tail = (state.get(field_name, "") + text)[-self.repeat_window_chars:]
        state[field_name] = tail
        detected = self._detect_repeated_suffix(tail)
        if detected is None:
            return

        repeated_unit, repeat_count = detected
        raise build_error(
            StatusCode.MODEL_CALL_FAILED,
            error_msg=(
                f"{_REPEAT_ERROR_MARKER}: field={field_name}, "
                f"unit={self._format_unit(repeated_unit)!r}, repeat_count={repeat_count}"
            ),
            details={"code": "model_repeated_output"},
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
            if self.repeat_retry_count < self.max_retries:
                delay = self.backoff_delay(self.repeat_retry_count)
                self.repeat_retry_count += 1
                logger.warning(
                    "[LLMRetryRail] retrying model call after repeated stream output "
                    f"({self.repeat_retry_count}/{self.max_retries}) after {delay:.2f}s backoff"
                )
                ctx.request_retry(delay_seconds=delay)
            else:
                self.repeat_retry_count = 0
            return

        if reason == "transient_invoke":
            if self.transient_invoke_retry_count < self.max_retries:
                delay = self.backoff_delay(self.transient_invoke_retry_count)
                self.transient_invoke_retry_count += 1
                logger.warning(
                    "[LLMRetryRail] retrying model call after transient invoke error "
                    f"({self.transient_invoke_retry_count}/{self.max_retries}) after {delay:.2f}s backoff: "
                    f"{ctx.exception!r}"
                )
                ctx.request_retry(delay_seconds=delay)
            else:
                self.transient_invoke_retry_count = 0
            return

        if self.stream_timeout_retry_count < self.max_retries:
            delay = self.backoff_delay(self.stream_timeout_retry_count)
            self.stream_timeout_retry_count += 1
            logger.warning(
                "[LLMRetryRail] retrying model call after stream frame timeout "
                f"({self.stream_timeout_retry_count}/{self.max_retries}) after {delay:.2f}s backoff"
            )
            ctx.request_retry(delay_seconds=delay)
        else:
            self.stream_timeout_retry_count = 0

    @staticmethod
    def _is_repeat_exception(exc: Optional[BaseException]) -> bool:
        return exc is not None and _REPEAT_ERROR_MARKER in str(exc)

    @staticmethod
    def _is_stream_timeout_exception(exc: Optional[BaseException]) -> bool:
        if exc is None:
            return False
        details = getattr(exc, "details", None)
        if isinstance(details, dict) and details.get("stage") in STREAM_TIMEOUT_STAGES:
            return True
        return any(marker in str(exc) for marker in _STREAM_TIMEOUT_MARKERS)

    @staticmethod
    def _is_transient_invoke_exception(exc: Optional[BaseException]) -> bool:
        if exc is None:
            return False

        seen: set[int] = set()
        current: Optional[BaseException] = exc
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            if LLMRetryRail._is_non_retryable_exception(current):
                return False
            if LLMRetryRail._looks_transient_exception(current):
                return True
            current = current.__cause__ or current.__context__

        return LLMRetryRail._looks_transient_exception(exc)

    @staticmethod
    def _is_non_retryable_exception(exc: BaseException) -> bool:
        message = str(exc).lower()
        return any(marker in message for marker in _NON_RETRYABLE_MESSAGE_MARKERS)

    @staticmethod
    def _looks_transient_exception(exc: BaseException) -> bool:
        type_name = type(exc).__name__.lower()
        if any(marker in type_name for marker in _TRANSIENT_TYPE_MARKERS):
            return True

        message = str(exc).lower()
        return any(marker in message for marker in _TRANSIENT_MESSAGE_MARKERS)


__all__ = [
    "LLMRetryRail",
]
