from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from openjiuwen.core.context_engine.base import ContextWindow
from openjiuwen.core.foundation.llm import AssistantMessage, BaseMessage, UserMessage


class CompressionErrorKind(str, Enum):
    CONTEXT_OVERFLOW = "context_overflow"
    RATE_LIMIT = "rate_limit"
    AUTHENTICATION = "authentication"
    TIMEOUT = "timeout"
    GATEWAY_TIMEOUT = "gateway_timeout"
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
# 504 means the gateway gave up waiting, usually because the compression prompt
# is too large for the upstream to finish in time. Retrying it unchanged only
# burns the whole compression budget, so it gets its own fast-fail kind instead
# of joining the transient server-unstable family.
_GATEWAY_TIMEOUT_MARKERS = ("gateway timeout", "gateway_timeout", "504")
_SERVER_UNSTABLE_MARKERS = (
    "internal server error",
    "service unavailable",
    "bad gateway",
    "overloaded",
    "temporarily unavailable",
    "500",
    "502",
    "503",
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

    def __init__(self, model: Any) -> None:
        self._model = model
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
        messages = self.build_messages(request)
        kwargs: dict[str, Any] = {
            "messages": messages,
            "tools": request.tools,
            **model_invoke_kwargs,
        }
        if request.output_parser is not None:
            kwargs["output_parser"] = request.output_parser
        try:
            response = await self._model.invoke(**kwargs)
        except Exception as exc:
            raise classify_compression_error(exc) from exc
        self._last_response = response
        return CompressionResult(
            response=response,
            usage=getattr(response, "usage_metadata", None) or getattr(response, "usage", None),
        )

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
    if status_code == 504 or _contains_any(normalized, _GATEWAY_TIMEOUT_MARKERS):
        return CompressionErrorKind.GATEWAY_TIMEOUT
    if isinstance(error, TimeoutError) or _contains_any(normalized, _TIMEOUT_MARKERS):
        return CompressionErrorKind.TIMEOUT
    if _contains_any(normalized, _SERVER_UNSTABLE_MARKERS) or status_code in {500, 502, 503}:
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
        for attr in ("params", "details"):
            container = getattr(current, attr, None)
            if not isinstance(container, dict):
                continue
            code = _coerce_status_code(container.get("status_code"))
            if code is not None:
                return code
            # Aggregated routing errors carry per-deployment codes in a
            # "failures" list with no top-level status_code; without this the
            # 504 is misread as a transient failure and retried.
            failures = container.get("failures")
            if isinstance(failures, list):
                codes: list[int] = []
                for failure in failures:
                    if isinstance(failure, dict):
                        code = _coerce_status_code(failure.get("status_code"))
                        if code is not None:
                            codes.append(code)
                if codes:
                    # Prefer 504: it is the one code that changes the verdict
                    # (gateway gave up waiting -> fast fail). A router that
                    # reports a mix of failures must not be downgraded to the
                    # transient 502 branch just because 502 came first.
                    return 504 if 504 in codes else codes[0]
        current = getattr(current, "cause", None) or getattr(current, "__cause__", None)
    return None


def _coerce_status_code(value: Any) -> int | None:
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None
