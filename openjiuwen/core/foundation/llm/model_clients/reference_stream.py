# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consume one explicitly opted-in Anthropic response without public streaming."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
import inspect
import re
import time
from typing import Any

import httpx

from openjiuwen.core.foundation.llm.schema.message import AssistantMessage
from openjiuwen.core.foundation.llm.schema.reference_stream import (
    IncompleteReferenceStreamError, ReferenceStreamContract, ReferenceStreamEvent, ReferenceStreamTimeoutError,
)

_USAGE_KEYS = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")
_STOP_REASONS = {
    "end_turn", "max_tokens", "stop_sequence", "tool_use", "pause_turn", "refusal", "model_context_window_exceeded",
}
_ERROR_CODES = {"overloaded_error", "rate_limit_error", "api_error", "invalid_request_error", "authentication_error",
                "permission_error", "not_found_error", "request_too_large"}
_EVENT_TYPES = {"message_start", "message_delta", "message_stop", "content_block_start", "content_block_delta",
                "content_block_stop", "text", "thinking", "signature", "input_json"}


def _error_type(error: BaseException) -> str:
    return f"{type(error).__module__}.{type(error).__qualname__}"[:200]


def _identifier(value: Any) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._:/+@-]{1,200}", value) else None


def _meaningful_output(event: Any) -> bool:
    """Inspect provider output, independently of any observer or diagnostic state."""
    kind = getattr(event, "type", None)
    if kind == "content_block_start":
        block = getattr(event, "content_block", None)
        block_type = getattr(block, "type", None)
        if block_type == "text":
            value = getattr(block, "text", None)
        elif block_type == "thinking":
            value = getattr(block, "thinking", None)
        elif block_type in {"tool_use", "server_tool_use"}:
            value = getattr(block, "name", None)
        else:
            return False
    elif kind == "content_block_delta":
        delta = getattr(event, "delta", None)
        attribute = {"text_delta": "text", "thinking_delta": "thinking", "input_json_delta": "partial_json"}.get(
            getattr(delta, "type", None)
        )
        value = getattr(delta, attribute, None) if attribute else None
    else:
        return False
    return isinstance(value, str) and bool(value)


class _ReferenceWatchdog:
    """Count only SDK-await time; no consumer or observer time renews its budget."""

    def __init__(self, contract: ReferenceStreamContract) -> None:
        self.first_output_timeout = contract.first_output_timeout
        self.idle_timeout = contract.idle_timeout
        self.progress_seen = False
        self.waited_seconds = 0.0

    def progress(self) -> None:
        self.progress_seen = True
        self.waited_seconds = 0.0

    async def wait(self, next_value: Callable[[], Awaitable[Any]]) -> Any:
        kind = "idle" if self.progress_seen else "first_output"
        budget = self.idle_timeout if self.progress_seen else self.first_output_timeout
        started = time.monotonic()
        try:
            if budget is None:
                return await next_value()
            remaining = budget - self.waited_seconds
            if remaining <= 0:
                raise ReferenceStreamTimeoutError(kind, budget_seconds=budget, waited_seconds=self.waited_seconds)
            timeout = asyncio.timeout(remaining)
            try:
                async with timeout:
                    return await next_value()
            except TimeoutError as error:
                if not timeout.expired():
                    raise
                raise ReferenceStreamTimeoutError(
                    kind, budget_seconds=budget,
                    waited_seconds=self.waited_seconds + time.monotonic() - started,
                ) from error
        finally:
            self.waited_seconds += time.monotonic() - started


class _Observations:
    def __init__(self, contract: ReferenceStreamContract) -> None:
        self.contract = contract
        self.started = time.monotonic()
        self.data: dict[str, Any] = {
            "first_output_timeout": contract.first_output_timeout,
            "idle_timeout": contract.idle_timeout,
        }
        self.usage: dict[str, int] = {}
        self.sdk_count = 0
        self.close_started = False
        self.close_deadline: float | None = None

    def emit(self, event: str, **extra: Any) -> None:
        if self.contract.observer is None:
            return
        try:
            data = {**self.data, **extra}
            observation = ReferenceStreamEvent(
                event=event, elapsed_seconds=time.monotonic() - self.started,
                sdk_event_count=self.sdk_count, usage=self.usage,
                usage_fields=tuple(sorted(self.usage)),
                usage_is_partial=not data.get("response_complete_seen", False), **data,
            )
            result = self.contract.observer(observation)
            # An incorrectly supplied async observer must not be awaited or leak a coroutine.
            if inspect.iscoroutine(result):
                result.close()
        except (Exception, asyncio.CancelledError):
            pass

    def incomplete(self, reason: str) -> IncompleteReferenceStreamError:
        return IncompleteReferenceStreamError(
            reason, response_opened=self.data.get("response_opened", False),
            message_stop_received=self.data.get("message_stop_received", False),
        )

    def start_close(self) -> None:
        if not self.close_started:
            self.close_started = True
            self.close_deadline = time.monotonic() + self.contract.cleanup_timeout
            self.emit("close_started")

    def capture_usage(self, usage: Any) -> None:
        if usage is None:
            return
        provided = getattr(usage, "model_fields_set", None)
        if provided is None:
            provided = set(usage) if isinstance(usage, Mapping) else set()
        for key in _USAGE_KEYS:
            if key not in provided:
                continue
            value = usage.get(key) if isinstance(usage, Mapping) else getattr(usage, key, None)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise self.incomplete("invalid_usage_format")
            self.usage[key] = value

    def progress(self, *, text: str = "", reasoning: str = "", tool: bool = False) -> None:
        if not text and not reasoning and not tool:
            return
        now = time.monotonic() - self.started
        first = "first_meaningful_seconds" not in self.data
        self.data["meaningful_event_count"] = self.data.get("meaningful_event_count", 0) + 1
        self.data["last_progress_seconds"] = now
        self.data.setdefault("first_meaningful_seconds", now)
        if first:
            self.emit("first_meaningful")
        for value, count, length, timestamp, event in (
            (reasoning, "reasoning_delta_count", "reasoning_length", "first_reasoning_seconds", "first_reasoning"),
            (text, "text_delta_count", "text_length", "first_text_seconds", "first_text"),
        ):
            if value:
                self.data[count] = self.data.get(count, 0) + 1
                self.data[length] = self.data.get(length, 0) + len(value)
                if timestamp not in self.data:
                    self.data[timestamp] = now
                    self.emit(event)
        self.emit("progress")

    def consume(self, event: Any) -> None:
        self.sdk_count += 1
        kind = getattr(event, "type", None)
        self.data["sdk_event_type"] = kind if kind in _EVENT_TYPES else "other"
        if self.sdk_count == 1:
            self.data["first_sdk_event_seconds"] = time.monotonic() - self.started
            self.emit("first_sdk_event")
        if kind == "message_start":
            message = getattr(event, "message", None)
            self.data.update(response_id=_identifier(getattr(message, "id", None)),
                             response_model=_identifier(getattr(message, "model", None)))
            self.capture_usage(getattr(message, "usage", None))
            self.emit("message_start")
        elif kind == "message_delta":
            self.capture_usage(getattr(event, "usage", None))
            self.emit("progress")
        elif kind == "content_block_start":
            block = getattr(event, "content_block", None)
            block_type = getattr(block, "type", None)
            tool = block_type in {"tool_use", "server_tool_use"}
            if tool:
                self.data["tool_block_count"] = self.data.get("tool_block_count", 0) + 1
            self.progress(text=getattr(block, "text", "") if block_type == "text" else "",
                          reasoning=getattr(block, "thinking", "") if block_type == "thinking" else "",
                          tool=tool and bool(getattr(block, "name", "")))
        elif kind == "content_block_delta":
            delta = getattr(event, "delta", None)
            delta_type = getattr(delta, "type", None)
            self.progress(text=getattr(delta, "text", "") if delta_type == "text_delta" else "",
                          reasoning=getattr(delta, "thinking", "") if delta_type == "thinking_delta" else "",
                          tool=delta_type == "input_json_delta" and bool(getattr(delta, "partial_json", "")))



class _ResponseStream(httpx.AsyncByteStream):
    """Keep this response's SDK-finally close errors secondary to reads."""

    def __init__(self, source: httpx.AsyncByteStream, state: _Observations) -> None:
        self.source = source
        self.state = state

    async def __aiter__(self):
        async for data in self.source:
            yield data

    async def aclose(self) -> None:
        self.state.start_close()
        try:
            async with asyncio.timeout(max(0, self.state.close_deadline - time.monotonic())):
                await self.source.aclose()
        except (Exception, asyncio.CancelledError) as error:
            self.state.data["close_error_type"] = _error_type(error)
            if isinstance(error, asyncio.CancelledError):
                raise


async def _cleanup(manager: Any, client: Any, owned: bool, state: _Observations) -> None:
    state.start_close()
    try:
        async with asyncio.timeout(max(0, state.close_deadline - time.monotonic())):
            try:
                if manager is not None:
                    await manager.__aexit__(None, None, None)
            finally:
                if owned:
                    await client.close()
    except (Exception, asyncio.CancelledError) as error:
        state.data["close_error_type"] = _error_type(error)
        state.emit("close_error", error_type=_error_type(error), failure_phase="close")
        if isinstance(error, asyncio.CancelledError):
            raise
    else:
        if state.data.get("close_error_type"):
            state.emit("close_error", error_type=state.data["close_error_type"], failure_phase="close")
        else:
            state.data["close_completed"] = True
            state.emit("close_completed")


async def invoke_reference_stream(
    client: Any, params: dict[str, Any], contract: ReferenceStreamContract, *, owned_client: bool,
    parse_response: Callable[[Any], Awaitable[AssistantMessage]],
) -> AssistantMessage:
    """Require a real message_stop, parse one latched Message, then release this response."""
    state = _Observations(contract)
    watchdog = _ReferenceWatchdog(contract)
    manager = None
    entered = False
    original: BaseException | None = None
    result = None
    phase = "response_open"
    try:
        # The SDK .stream API sets stream=True itself; no transport flag goes on the wire twice.
        stream_params = {key: value for key, value in params.items() if key != "stream"}
        manager = client.messages.stream(**stream_params)
        source = await watchdog.wait(manager.__aenter__)
        entered = True
        state.data["response_opened"] = True
        response = getattr(source, "response", None)
        state.data["http_status"] = getattr(response, "status_code", None)
        state.data["request_id"] = _identifier(getattr(response, "headers", {}).get("request-id"))
        state.emit("response_opened")
        if isinstance(getattr(response, "stream", None), httpx.AsyncByteStream):
            response.stream = _ResponseStream(response.stream, state)
        content_type = getattr(response, "headers", {}).get("content-type", "").split(";", 1)[0].strip().lower()
        if content_type != "text/event-stream":
            raise state.incomplete("unsupported_response_content_type")
        phase = "stream_receive"
        locked = None
        iterator = source.__aiter__()
        while True:
            try:
                event = await watchdog.wait(iterator.__anext__)
            except StopAsyncIteration:
                break
            if _meaningful_output(event):
                watchdog.progress()
            state.consume(event)
            if getattr(event, "type", None) != "message_stop":
                continue
            state.data["message_stop_received"] = True
            message = getattr(event, "message", None)
            if message is None or getattr(message, "role", None) != "assistant" or not isinstance(
                getattr(message, "content", None), list
            ):
                raise state.incomplete("invalid_stop_message")
            stop = getattr(message, "stop_reason", None)
            if stop is None:
                raise state.incomplete("missing_stop_reason")
            if stop not in _STOP_REASONS:
                raise state.incomplete("invalid_stop_reason")
            locked = message.model_copy(deep=True)
            state.data.update(stop_reason=stop, response_complete_seen=True)
            state.emit("message_stop")
            break
        if locked is None:
            raise state.incomplete("empty_stream" if state.sdk_count == 0 else "missing_message_stop")
        phase = "parse"
        result = await parse_response(locked)
        state.emit("last_progress")
        state.emit("stream_completed")
    except BaseException as error:
        original = error
        if isinstance(error, ReferenceStreamTimeoutError):
            state.data.update(
                timeout_kind=error.kind, timeout_source=error.source,
                timeout_budget_seconds=error.budget_seconds, timeout_waited_seconds=error.waited_seconds,
            )
        status = getattr(error, "status_code", None)
        if isinstance(status, int) and not isinstance(status, bool) and 100 <= status <= 599:
            state.data["http_status"] = status
        body = getattr(error, "body", None)
        error_body = body.get("error") if isinstance(body, Mapping) else None
        error_body = error_body if isinstance(error_body, Mapping) else body
        code = error_body.get("type") if isinstance(error_body, Mapping) else None
        if isinstance(code, str) and code in _ERROR_CODES:
            state.data["provider_error_code"] = code
        state.emit("last_progress")
        state.emit("stream_cancelled" if isinstance(error, asyncio.CancelledError) else "stream_error",
                   error_type=_error_type(error), failure_phase=phase)
    finally:
        try:
            await _cleanup(manager if entered else None, client, owned_client, state)
        except asyncio.CancelledError as cleanup_cancel:
            if original is not None and original is not cleanup_cancel:
                cleanup_cancel.__cause__ = original
            original = cleanup_cancel
    if original is not None:
        raise original
    return result
