from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from openjiuwen.core.common.logging import logger
from openjiuwen.core.context_engine.base import ContextWindow
from openjiuwen.core.foundation.llm import AssistantMessage, BaseMessage, UserMessage
from openjiuwen.core.foundation.llm.schema.message_chunk import AssistantMessageChunk


class CompressionErrorKind(str, Enum):
    CONTEXT_OVERFLOW = "context_overflow"
    RATE_LIMIT = "rate_limit"
    AUTHENTICATION = "authentication"
    TIMEOUT = "timeout"
    SERVER_UNSTABLE = "server_unstable"
    API_REQUEST_ERROR = "api_request_error"
    UNKNOWN = "unknown"


class CompressionError(Exception):
    """Structured error raised when a compression model call fails."""

    def __init__(
        self,
        *,
        kind: CompressionErrorKind,
        message: str,
        original_error: BaseException,
    ) -> None:
        self.kind = kind
        self.message = message
        self.original_error = original_error
        super().__init__(message)

    @property
    def is_context_overflow(self) -> bool:
        return self.kind == CompressionErrorKind.CONTEXT_OVERFLOW


_CONTEXT_OVERFLOW_MARKERS = (
    "context length",
    "context_length",
    "maximum context",
    "max context",
    "token limit",
    "too many tokens",
    "prompt is too long",
    "input is too long",
    "request too large",
    "413",
)

_RATE_LIMIT_MARKERS = ("rate_limit", "rate limit", "too many requests", "429")
_AUTHENTICATION_MARKERS = ("authentication", "unauthorized", "invalid api key", "api key invalid", "401", "403")
_TIMEOUT_MARKERS = ("timeout", "timed out", "read timeout", "connect timeout")
_SERVER_UNSTABLE_MARKERS = (
    "internal server error",
    "service unavailable",
    "bad gateway",
    "gateway timeout",
    "overloaded",
    "temporarily unavailable",
    "500",
    "502",
    "503",
    "504",
)
_API_REQUEST_MARKERS = ("bad request", "invalid request", "400")


@dataclass(frozen=True)
class CompressionRequest:
    prompt: str
    context_messages: list[BaseMessage] = field(default_factory=list)
    system_messages: list[BaseMessage] = field(default_factory=list)
    tools: list[Any] | None = None
    exclude_recent_messages: int = 0
    output_parser: Any = None

    @classmethod
    def from_context_window(
        cls,
        *,
        prompt: str,
        context_window: ContextWindow,
        exclude_recent_messages: int = 0,
        output_parser: Any = None,
    ) -> "CompressionRequest":
        return cls(
            prompt=prompt,
            system_messages=list(context_window.system_messages or []),
            context_messages=list(context_window.context_messages or []),
            tools=list(context_window.tools or []),
            exclude_recent_messages=exclude_recent_messages,
            output_parser=output_parser,
        )


@dataclass(frozen=True)
class CompressionResult:
    """Normalized compaction response while preserving raw model response access."""

    response: Any
    usage: Any = None
    error: Exception | None = None

    @property
    def content(self) -> str:
        return getattr(self.response, "content", "") or ""

    def __getattr__(self, item: str) -> Any:
        return getattr(self.response, item)


class CompressionExecutor:
    """Shared model invocation wrapper for compaction calls using main-agent prefix context."""

    def __init__(self, model: Any, *, enable_streaming: bool = False) -> None:
        self._model = model
        self._enable_streaming = bool(enable_streaming)
        self._last_response: Any = None

    @property
    def last_response(self) -> Any:
        return self._last_response

    def rebind_model(self, model: Any) -> None:
        """Bind an isolated executor copy to a model and discard its old response."""
        self._model = model
        self._last_response = None

    async def invoke_stream(
        self,
        request: CompressionRequest,
        **model_invoke_kwargs: Any,
    ) -> CompressionResult:
        """Invoke the compression model over the streaming API.

        The chunk stream is aggregated into a single message so that every
        downstream consumer (usage accounting, snapshot extraction) keeps
        working unchanged. Streaming keeps the connection alive while the
        model is still generating, which matters for gateways that drop
        idle non-streaming requests.
        """
        messages = self.build_messages(request)
        kwargs: dict[str, Any] = {
            "messages": messages,
            "tools": request.tools,
            **model_invoke_kwargs,
        }
        if request.output_parser is not None:
            kwargs["output_parser"] = request.output_parser
        try:
            parts: list[str] = []
            usage = None
            finish_reason = None
            async for chunk in self._model.stream(**kwargs):
                content = getattr(chunk, "content", None)
                if isinstance(content, str):
                    if content:
                        parts.append(content)
                elif isinstance(content, list):
                    for item in content:
                        if isinstance(item, str):
                            if item:
                                parts.append(item)
                        elif isinstance(item, dict):
                            text = item.get("text")
                            if isinstance(text, str) and text:
                                parts.append(text)
                chunk_usage = getattr(chunk, "usage_metadata", None)
                if chunk_usage:
                    usage = chunk_usage
                reason = getattr(chunk, "finish_reason", None)
                if reason and reason != "null":
                    finish_reason = reason
            response = AssistantMessage(
                content="".join(parts),
                usage_metadata=usage,
                finish_reason=finish_reason or "stop",
            )
        except Exception as exc:
            raise classify_compression_error(exc) from exc
        self._last_response = response
        return CompressionResult(response=response, usage=usage)

    async def invoke(
        self,
        request: CompressionRequest,
        **model_invoke_kwargs: Any,
    ) -> CompressionResult:
        """Execute a compaction model call via non-streaming invoke or opt-in streaming."""
        messages = self.build_messages(request)
        scope_cm = (
            self._model.compression_operation()
            if hasattr(self._model, "compression_operation")
            else contextlib.nullcontext()
        )
        with scope_cm as op_scope:
            if self._enable_streaming:
                response = await self._invoke_streaming(messages, request, model_invoke_kwargs)
            else:
                response = await self._invoke_non_streaming(messages, request, model_invoke_kwargs)
            self._last_response = response
            if op_scope is not None:
                op_scope.mark_succeeded()
            return CompressionResult(
                response=response,
                usage=getattr(response, "usage_metadata", None) or getattr(response, "usage", None),
            )

    async def _invoke_non_streaming(
        self,
        messages: list[BaseMessage],
        request: CompressionRequest,
        model_invoke_kwargs: dict[str, Any],
    ) -> Any:
        invoke_kwargs: dict[str, Any] = {
            "messages": messages,
            "tools": request.tools,
            **model_invoke_kwargs,
        }
        if request.output_parser is not None:
            invoke_kwargs["output_parser"] = request.output_parser
        try:
            return await self._model.invoke(**invoke_kwargs)
        except Exception as exc:
            raise classify_compression_error(exc) from exc

    async def _invoke_streaming(
        self,
        messages: list[BaseMessage],
        request: CompressionRequest,
        model_invoke_kwargs: dict[str, Any],
    ) -> Any:
        stream_kwargs: dict[str, Any] = {
            "messages": messages,
            "tools": request.tools,
            **model_invoke_kwargs,
        }
        # output_parser is deliberately absent from stream_kwargs: client
        # streaming parsers run incrementally per chunk (and the OpenAI client
        # disables its affinity-gateway fast path when one is set), so parsing
        # happens once here on the reassembled message instead. compaction_timeout
        # is never passed either: Model.stream()'s TTFT/idle watchdog governs,
        # while the global transport timeout stays the outer backstop.
        received_any_chunk = False
        try:
            accumulated: AssistantMessageChunk | None = None
            async with contextlib.aclosing(self._model.stream(**stream_kwargs)) as stream_iterator:
                async for chunk in stream_iterator:
                    received_any_chunk = True
                    # LLM_STREAM_OUTPUT transform callbacks may yield objects
                    # that are not message chunks; only real chunks accumulate.
                    if isinstance(chunk, AssistantMessageChunk):
                        accumulated = accumulated + chunk if accumulated is not None else chunk
            response = (
                AssistantMessage.model_validate(accumulated.model_dump())
                if accumulated is not None
                else AssistantMessage(content="")
            )
            if request.output_parser is not None and response.content:
                try:
                    response.parser_content = await request.output_parser.parse(response.content)
                except Exception as parser_error:
                    logger.warning(
                        "[CompressionExecutor] output parser failed on reassembled stream: %s",
                        parser_error,
                    )
                    response.parser_content = None
            return response
        except Exception as exc:
            if not _should_fallback_to_invoke(exc, received_any_chunk=received_any_chunk):
                raise classify_compression_error(exc) from exc
            logger.warning(
                "[CompressionExecutor] streaming is unsupported by the endpoint before the first "
                "chunk (%s); falling back to non-streaming invoke().",
                exc,
            )
            return await self._invoke_non_streaming(messages, request, model_invoke_kwargs)

    @staticmethod
    def build_context_messages(request: CompressionRequest) -> list[BaseMessage]:
        """Build the seed context used by forked-agent executors.

        ``build_messages`` appends the compression prompt as a user message,
        which is correct for a direct model call.  A ReAct agent receives the
        prompt through ``agent.invoke`` instead, so agent executors need the
        system/context prefix without duplicating the prompt.
        """
        context_messages = list(request.context_messages)
        if request.exclude_recent_messages > 0:
            keep_count = max(len(context_messages) - request.exclude_recent_messages, 0)
            context_messages = context_messages[:keep_count]
        return [
            *list(request.system_messages or []),
            *context_messages,
        ]

    @staticmethod
    def build_messages(request: CompressionRequest) -> list[BaseMessage]:
        return [
            *CompressionExecutor.build_context_messages(request),
            UserMessage(content=request.prompt),
        ]


def classify_compression_error(error: BaseException) -> CompressionError:
    message = _error_text(error)
    return CompressionError(
        kind=_classify_compression_error_kind(error, message),
        message=message or error.__class__.__name__,
        original_error=error,
    )


def _classify_compression_error_kind(error: BaseException, message: str) -> CompressionErrorKind:
    normalized = message.lower()
    status_code = _extract_status_code(error)
    if _contains_any(normalized, _CONTEXT_OVERFLOW_MARKERS):
        return CompressionErrorKind.CONTEXT_OVERFLOW
    if status_code == 413:
        return CompressionErrorKind.CONTEXT_OVERFLOW
    if _contains_any(normalized, _RATE_LIMIT_MARKERS) or status_code == 429:
        return CompressionErrorKind.RATE_LIMIT
    if _contains_any(normalized, _AUTHENTICATION_MARKERS) or status_code in {401, 403}:
        return CompressionErrorKind.AUTHENTICATION
    if isinstance(error, TimeoutError) or _contains_any(normalized, _TIMEOUT_MARKERS):
        return CompressionErrorKind.TIMEOUT
    if _contains_any(normalized, _SERVER_UNSTABLE_MARKERS) or status_code in {500, 502, 503, 504}:
        return CompressionErrorKind.SERVER_UNSTABLE
    if _contains_any(normalized, _API_REQUEST_MARKERS) or status_code == 400:
        return CompressionErrorKind.API_REQUEST_ERROR
    return CompressionErrorKind.UNKNOWN


def _contains_any(text: str, markers: tuple[str, ...]) -> bool:
    return any(marker in text for marker in markers)


def _error_text(error: BaseException) -> str:
    parts: list[str] = []
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        parts.append(str(current))
        status = getattr(current, "status", None)
        if status is not None:
            parts.append(str(status))
            parts.append(str(getattr(status, "name", "")))
            parts.append(str(getattr(status, "errmsg", "")))
        for attr in ("code", "status_code", "request_id", "type"):
            value = getattr(current, attr, None)
            if value is not None:
                parts.append(str(value))
        for attr in ("params", "details"):
            value = getattr(current, attr, None)
            if value:
                parts.append(str(value))
        current = getattr(current, "cause", None) or getattr(current, "__cause__", None)
    return " ".join(part for part in parts if part).strip()


def _extract_status_code(error: BaseException) -> int | None:
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        for attr in ("status_code", "status"):
            value = getattr(current, attr, None)
            code = _coerce_status_code(value)
            if code is not None:
                return code
        response = getattr(current, "response", None)
        if response is not None:
            code = _coerce_status_code(getattr(response, "status_code", None))
            if code is not None:
                return code
        current = getattr(current, "cause", None) or getattr(current, "__cause__", None)
    return None


def _coerce_status_code(value: Any) -> int | None:
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


# Stream-unsupported fallback gate: strict, fail-closed, and only consulted
# for failures that happen strictly before the first stream chunk.
_CLIENT_STREAM_ERROR_PREFIX = re.compile(
    r"\b(?:openai|anthropic|responses)\s+api\s+(?:async\s+)?stream\s+error:?"
)
_STREAM_UNSUPPORTED_MESSAGE = re.compile(r"(?:\bstream(?:ing)?\b|\bsse\b|text/event-stream)(?!_options)")
_STREAM_REFUSAL_MARKERS = (
    "unsupported",
    "not support",
    "does not support",
    "doesn't support",
    "not allowed",
    "not permitted",
    "disabled",
    "must be false",
    "cannot be true",
    "不支持",
    "不允许",
)
_STREAM_UNSUPPORTED_STATUS_CODES = {400, 405, 422, 501}
_UNSUPPORTED_STREAM_PARAM_CODES = {"unknown_parameter", "unrecognized_parameter", "unsupported_parameter"}


def _extract_http_status_codes(error: BaseException) -> list[int]:
    """Collect HTTP status codes (100-599) across the full exception chain.

    Ignores non-HTTP internal framework codes (e.g., 181001) so outer wrapper
    exceptions cannot shadow an inner provider HTTP 400/405/422/501 status.
    """
    codes: list[int] = []
    for current in _iter_exception_chain(error):
        for attr in ("status_code", "status"):
            code = _coerce_status_code(getattr(current, attr, None))
            if code is not None and 100 <= code <= 599 and code not in codes:
                codes.append(code)
        response = getattr(current, "response", None)
        if response is not None:
            code = _coerce_status_code(getattr(response, "status_code", None))
            if code is not None and 100 <= code <= 599 and code not in codes:
                codes.append(code)
    return codes


def _should_fallback_to_invoke(error: BaseException, *, received_any_chunk: bool) -> bool:
    """Whether a failed stream() call may fall back to non-streaming invoke().

    Returns ``True`` only when the failure happened before any chunk arrived,
    is neither a cancellation nor a timeout, is neither an auth, quota,
    rate-limit, context-overflow nor 5xx error (except HTTP 501 Not Implemented),
    and the endpoint explicitly signalled that streaming itself is unsupported.
    Anything else fails closed so watchdog timeouts stay on the streaming retry
    ladder.
    """
    if received_any_chunk or isinstance(error, asyncio.CancelledError) or _is_timeout_error(error):
        return False
    http_codes = _extract_http_status_codes(error)
    disallowed_http = any(
        code in {401, 403, 408, 413, 429} or (code >= 500 and code != 501)
        for code in http_codes
    )
    if disallowed_http:
        return False
    kind = classify_compression_error(error).kind
    return (
        kind in {CompressionErrorKind.API_REQUEST_ERROR, CompressionErrorKind.UNKNOWN}
        and _error_indicates_stream_unsupported(error)
    )


def _is_timeout_error(error: BaseException) -> bool:
    for item in _iter_exception_chain(error):
        if isinstance(item, TimeoutError):
            return True
    text = _error_text(error).lower()
    if "llm stream timeout" in text or "stream frame timeout" in text:
        return True
    return classify_compression_error(error).kind == CompressionErrorKind.TIMEOUT


def _iter_exception_chain(error: BaseException):
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = (
            getattr(current, "cause", None)
            or getattr(current, "__cause__", None)
            or getattr(current, "__context__", None)
        )


def _error_indicates_stream_unsupported(error: BaseException) -> bool:
    for item in _iter_exception_chain(error):
        if isinstance(item, NotImplementedError):
            return True
    http_codes = _extract_http_status_codes(error)
    if not any(code in _STREAM_UNSUPPORTED_STATUS_CODES for code in http_codes):
        return False
    structured = _structured_stream_param_rejection(error)
    if structured is not None:
        return structured
    # Strip model-client stream wrapper prefixes ("openAI API async stream error:",
    # etc.) so unrelated 400s like "does not support disabled thinking" or
    # "Unsupported parameter: stream_options" cannot match "stream" from our own
    # wrapper text.
    text = _CLIENT_STREAM_ERROR_PREFIX.sub("", _error_text(error).lower())
    if not _STREAM_UNSUPPORTED_MESSAGE.search(text):
        return False
    return any(marker in text for marker in _STREAM_REFUSAL_MARKERS)


def _structured_stream_param_rejection(error: BaseException) -> bool | None:
    """Inspect structured error bodies for a named ``param``.

    Returns ``True`` when ``param == "stream"`` is refused as unsupported,
    ``False`` when a structured body explicitly names another parameter (such as
    ``stream_options`` or ``temperature``) or reports a non-refusal error on
    ``stream`` (such as ``invalid_type``), and ``None`` when no structured
    ``param`` is present so the caller may inspect unstructured message text.
    """
    saw_named_param = False
    for item in _iter_exception_chain(error):
        body = getattr(item, "body", None)
        if not isinstance(body, Mapping):
            continue
        details = body.get("error", body)
        if not isinstance(details, Mapping):
            continue
        param = str(details.get("param") or "").strip().lower()
        if not param:
            continue
        saw_named_param = True
        if param != "stream":
            continue
        code = str(details.get("code") or "").lower()
        message = str(details.get("message") or "").lower()
        if code in _UNSUPPORTED_STREAM_PARAM_CODES:
            return True
        if any(marker in message for marker in _STREAM_REFUSAL_MARKERS):
            return True
    return False if saw_named_param else None
