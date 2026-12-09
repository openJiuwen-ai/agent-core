# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""HTTP transport shared by API key and account Responses clients.

This module is responsible only for HTTP I/O: sending requests and
iterating SSE events. All request-body construction and response
parsing is handled by :mod:`responses_utils`.
"""

from __future__ import annotations

import asyncio
import http.cookiejar
import re
import threading
from contextlib import AsyncExitStack
from typing import Any, AsyncIterator, Callable, Hashable, Iterable, Mapping, Optional, Union

import httpx

from openjiuwen.core.common.logging import llm_logger as logger
from openjiuwen.core.foundation.llm.schema.message import AssistantMessage
from openjiuwen.core.foundation.llm.schema.message_chunk import AssistantMessageChunk
from openjiuwen.core.foundation.llm.utils.openai_urls import normalize_openai_base_url
from openjiuwen.core.foundation.llm.utils.request_parameter_fallback import RequestParameterFallback
from openjiuwen.core.runner.callback import trigger
from openjiuwen.core.runner.callback.events import LLMCallEvents
from openjiuwen.extensions.external_provider.openai_auth.openai_account_auth import DEFAULT_OPENAI_ACCOUNT_BASE_URL
from openjiuwen.core.foundation.llm.utils.responses_utils import (
    build_headers,
    message_from_stream_chunk,
    OpenAIAccountResponsesError,
    parse_sse_block,
    ResponsesStreamInterruptedError,
    ResponsesStreamParser,
    raise_for_http_error,
)

# How much of a body with no events goes into the missing-closing-event error.
_BODY_SAMPLE_CHARS = 200


async def _close_quietly(client: httpx.AsyncClient) -> bool:
    """Close a client; a failure is only logged. Returns whether it closed."""
    try:
        await client.aclose()
    except Exception as exc:
        logger.warning("Error closing Responses HTTP client: %s", exc)
        return False
    return True


class _NoCookies(http.cookiejar.DefaultCookiePolicy):
    """Stores no cookie, so no cookie is sent back."""

    def set_ok(self, cookie: http.cookiejar.Cookie, request: Any) -> bool:
        return False


class SharedResponsesClients:
    """Long-lived Responses HTTP clients, one per connection key and event loop.

    An HTTP client can use its pooled connections only on the event loop that
    opened them. So each running loop gets its own client for a key: a call
    in a new ``asyncio.run()``, or in another thread with its own loop, never
    reuses a client from another loop. Clients of a closed loop are dropped
    at the next lookup, without awaiting a close their loop can no longer run.
    """

    def __init__(self) -> None:
        self._clients: dict[Hashable, dict[asyncio.AbstractEventLoop, httpx.AsyncClient]] = {}
        # Threads that run their own event loops share one cache.
        self._lock = threading.Lock()
        # Closes handed to other loops by ``aclose``, until they finish.
        self._closing: set[asyncio.Task] = set()

    def get_or_create(self, key: Hashable, make_client: Callable[[], httpx.AsyncClient]) -> httpx.AsyncClient:
        """Return the open client for ``key`` on the running loop, building it on first use."""
        loop = asyncio.get_running_loop()
        with self._lock:
            for clients in self._clients.values():
                for closed_loop in [other for other in clients if other.is_closed()]:
                    del clients[closed_loop]
            clients = self._clients.setdefault(key, {})
            client = clients.get(loop)
            if client is None or client.is_closed:
                client = make_client()
                clients[loop] = client
                logger.info("Created shared long-lived Responses HTTP client.")
        return client

    async def aclose(self, keys: Optional[Iterable[Hashable]] = None) -> int:
        """Close and forget the clients for ``keys`` (all keys when ``None``).

        Clients of the running loop are closed here. A client can't be closed
        from another loop, so a client of another loop that is not closed (one
        running in another thread, say) is closed on its own loop: the close
        is handed to that loop and runs the next time it runs, without this
        call waiting for it. Clients of a closed loop are only forgotten, as
        at lookup. Returns how many clients were closed or handed to their
        loop to close.
        """
        loop = asyncio.get_running_loop()
        with self._lock:
            if keys is None:
                dropped = list(self._clients.values())
                self._clients.clear()
            else:
                dropped = [self._clients.pop(key) for key in set(keys) if key in self._clients]
        closed = 0
        for clients in dropped:
            for owner, client in clients.items():
                if owner is loop:
                    closed += await _close_quietly(client)
                else:
                    closed += self._close_on_own_loop(owner, client)
        return closed

    def _close_on_own_loop(self, owner: asyncio.AbstractEventLoop, client: httpx.AsyncClient) -> bool:
        """Hand the close of ``client`` to ``owner``, the loop its connections belong to."""
        if owner.is_closed():
            return False

        def start_close() -> None:
            # Created on the owner loop, so a loop closed before it runs again
            # drops the callback without leaving a coroutine never awaited.
            task = owner.create_task(_close_quietly(client))
            # The loop keeps only a weak reference to its tasks.
            self._closing.add(task)
            task.add_done_callback(self._closing.discard)

        try:
            owner.call_soon_threadsafe(start_close)
        except RuntimeError:  # the loop closed in the meantime
            return False
        return True

    def clear(self) -> None:
        """Forget every client without closing it (for test isolation)."""
        with self._lock:
            self._clients.clear()

    def snapshot(self) -> dict[Hashable, httpx.AsyncClient]:
        """The running loop's open clients by key, for inspection and tests."""
        loop = asyncio.get_running_loop()
        with self._lock:
            return {
                key: clients[loop]
                for key, clients in self._clients.items()
                if loop in clients and not clients[loop].is_closed
            }


class OpenAIAccountResponsesTransport:
    """HTTP-only transport for the OpenAI account Responses API.

    Handles streaming, SSE iteration, and auth headers.  Format
    conversion (messages → input items, tools, parsing response
    payloads) lives in :mod:`responses_utils`.

    By default the transport owns one HTTP client and closes it in
    :meth:`aclose`. With ``shared_clients`` it borrows a long-lived client
    from that cache instead (one per ``shared_client_key`` and event loop)
    and never closes it: the cache's owner does. ``timeout_seconds`` is
    applied to each request, so transports with different timeouts can share
    a client. The first transport to ask for a key builds the client with its
    own ``transport``, ``verify`` and ``proxy``; later transports with the
    same key get that client whatever they pass. So the key must cover every
    setting that shapes the client.
    """

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_OPENAI_ACCOUNT_BASE_URL,
        timeout_seconds: float = 60.0,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        verify: Union[bool, str, Any] = True,
        proxy: Optional[str] = None,
        max_retries: int = 0,
        request_fallback: Optional[RequestParameterFallback] = None,
        shared_clients: Optional[SharedResponsesClients] = None,
        shared_client_key: Hashable = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self._transport = transport
        self._verify = verify
        self._proxy = proxy
        self._max_retries = max(0, int(max_retries or 0))
        self._request_fallback = request_fallback or RequestParameterFallback(
            "OpenAI", "OpenAI Responses", retry_without_stop=True,
        )
        self._client: Optional[httpx.AsyncClient] = None
        self._shared_clients = shared_clients
        self._shared_client_key = shared_client_key

    async def create_response(
        self,
        *,
        body: dict[str, Any],
        access_token: Optional[str],
        model_name: Optional[str] = None,
        session_id: Optional[str] = None,
        extra_headers: Optional[dict[str, str]] = None,
        reply_origin: Optional[Mapping[str, str]] = None,
    ) -> AssistantMessage:
        """Send a request and accumulate the streamed chunks into a single message.

        ``access_token=None`` sends no ``Authorization`` header (see :func:`build_headers`).
        ``reply_origin`` is saved with the reply's items (see :class:`ResponsesStreamParser`).
        """
        final_chunk: Optional[AssistantMessageChunk] = None
        async for chunk in self.stream_response(
            body=body,
            access_token=access_token,
            model_name=model_name,
            session_id=session_id,
            extra_headers=extra_headers,
            reply_origin=reply_origin,
        ):
            final_chunk = final_chunk + chunk if final_chunk else chunk
        return message_from_stream_chunk(final_chunk)

    async def stream_response(
        self,
        *,
        body: dict[str, Any],
        access_token: Optional[str],
        model_name: Optional[str] = None,
        session_id: Optional[str] = None,
        extra_headers: Optional[dict[str, str]] = None,
        reply_origin: Optional[Mapping[str, str]] = None,
        stream_events: bool = False,
    ) -> AsyncIterator[AssistantMessageChunk]:
        """Stream response chunks from the Responses API.

        ``access_token=None`` sends no ``Authorization`` header (see :func:`build_headers`).
        ``reply_origin`` is saved with the reply's items (see :class:`ResponsesStreamParser`).
        ``stream_events=True`` adds typed updates to the chunks (see :class:`ResponsesStreamParser`).
        The error of a failure after the first event then carries its update in ``stream_update``.

        Raises:
            ResponsesStreamInterruptedError: When the stream breaks before its closing
                event: the connection drops, the stream ends early, or an event is garbled.
            OpenAIAccountResponsesError: When the request is refused, or the stream
                reports a failed or cancelled response.
        """
        stream_body = dict(body)
        stream_body["stream"] = True
        effective_model = model_name or str(body.get("model") or "")
        client = await self._get_client()
        headers = build_headers(access_token=access_token, session_id=session_id, extra_headers=extra_headers)
        async with AsyncExitStack() as connection:
            async def open_response(**request_body) -> httpx.Response:
                response = await connection.enter_async_context(
                    client.stream(
                        "POST",
                        self._responses_url(),
                        json=request_body,
                        headers=headers,
                        timeout=self._request_timeout(),
                    )
                )
                if response.status_code >= 400:
                    await response.aread()
                    try:
                        raise_for_http_error(response)
                    except OpenAIAccountResponsesError:
                        await connection.aclose()
                        raise
                return response

            # Retry only while opening the response. SSE events belong to the accepted request.
            response = await self._request_fallback.call(open_response, stream_body, is_stream=True)
            # httpx transport retries only cover failed connects and are not
            # reported back, so the retry count is unknown here.
            await trigger(
                LLMCallEvents.LLM_RESPONSE_STARTED,
                model_name=effective_model,
                retry_count=None,
            )
            parser = ResponsesStreamParser(model_name=effective_model, origin=reply_origin, stream_events=stream_events)
            try:
                reader = _SSEBlockReader()
                read_error: Optional[httpx.HTTPError] = None
                try:
                    async for text in response.aiter_text():
                        for block in reader.feed(text):
                            chunk = _parse_block(parser, reader, block)
                            if chunk:
                                yield chunk
                except ResponsesStreamInterruptedError as exc:
                    # A garbled event: parse_sse_block cannot know what came before it.
                    exc.partial = parser.partial_output()
                    raise
                except (httpx.TransportError, httpx.DecodingError) as exc:
                    read_error = exc

                # The last block has no blank line after it: the body ended, or the connection
                # dropped, right after it. It may still hold the closing event.
                try:
                    chunk = _parse_block(parser, reader, reader.flush())
                except ResponsesStreamInterruptedError as exc:
                    if read_error is not None:
                        chunk = None  # The drop cut this block short; the drop is the reason.
                    else:
                        raise ResponsesStreamInterruptedError(
                            "Responses stream ended in the middle of an event, before its closing event.",
                            reason=ResponsesStreamInterruptedError.MISSING_CLOSING_EVENT,
                            partial=parser.partial_output(),
                        ) from exc
                if chunk:
                    yield chunk

                if read_error is not None:
                    if not parser.finished:
                        raise _read_error(read_error, parser.partial_output()) from read_error
                    logger.debug("Ignored a Responses stream read error after the closing event: %s", read_error)
                elif not parser.finished:
                    # Without its closing event the reply may be cut short, for example in the
                    # middle of a tool call's arguments, so it must not count as an answer.
                    raise ResponsesStreamInterruptedError(
                        _missing_closing_event_message(response, reader),
                        reason=ResponsesStreamInterruptedError.MISSING_CLOSING_EVENT,
                        partial=parser.partial_output(),
                    )
            except OpenAIAccountResponsesError as exc:
                # For a caller who asked for typed updates; the client sends it once it has reported the error.
                exc.stream_update = parser.failure_chunk(exc)
                raise

    async def aclose(self) -> None:
        """Close the HTTP client this transport owns, if one has been created.

        A borrowed shared client is left open for the other transports using it.
        A failure while closing is only logged, so it can't replace the error
        that ended the call.
        """
        if self._client is not None:
            client, self._client = self._client, None
            await _close_quietly(client)

    def _responses_url(self) -> str:
        # Clean the base with Chat mode's rule (trim spaces, a trailing / and /chat/completions),
        # and never add /responses twice.
        base = normalize_openai_base_url(self.base_url)
        if base.endswith("/responses"):
            return base
        return f"{base}/responses"

    def _request_timeout(self) -> httpx.Timeout:
        return httpx.Timeout(max(5.0, float(self.timeout_seconds)))

    async def _get_client(self) -> httpx.AsyncClient:
        if self._shared_clients is not None:
            return self._shared_clients.get_or_create(self._shared_client_key, self._make_client)
        if self._client is None:
            self._client = self._make_client()
        elif self._client.is_closed:
            old_client = self._client
            self._client = None
            try:
                await old_client.aclose()
            except Exception as exc:
                logger.warning(
                    "Failed to close stale OpenAI account Responses client before recreating it: %s",
                    exc,
                )
            self._client = self._make_client()
        return self._client

    def _make_client(self) -> httpx.AsyncClient:
        kwargs: dict[str, Any] = {
            "timeout": self._request_timeout(),
            # Keep no cookies. Each request carries its own token, and a cookie
            # kept by a shared client would go out with the next caller's token
            # (another account logged in to the same token store, say).
            "cookies": http.cookiejar.CookieJar(policy=_NoCookies()),
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport
        else:
            kwargs["transport"] = httpx.AsyncHTTPTransport(
                verify=self._verify,
                proxy=self._proxy,
                retries=self._max_retries,
                # Same pool as the Chat client: httpx's default 5s keep-alive
                # drops idle connections between calls spaced further apart.
                limits=httpx.Limits(
                    max_connections=100,
                    max_keepalive_connections=20,
                    keepalive_expiry=60.0,
                ),
            )
        return httpx.AsyncClient(**kwargs)


class _SSEBlockReader:
    """Split a Responses stream body into SSE blocks (the lines between blank lines).

    Lines end only at ``\\r\\n``, ``\\n`` or ``\\r``, as the SSE format says. httpx's
    ``aiter_lines`` also splits at U+2028, U+2029, U+0085 and the other characters
    ``str.splitlines`` treats as line breaks. JSON allows those unescaped inside strings,
    so a valid event would be cut in two.
    """

    _LINE_BREAK = re.compile(r"\r\n|\r|\n")

    def __init__(self) -> None:
        self._line: list[str] = []
        self._block: list[str] = []
        # A "\r" ended the last piece, so a "\n" starting the next one belongs to it.
        self._after_cr = False
        # The start of the body and whether any event was read, for the missing-closing-event error.
        self.body_start = ""
        self.saw_event = False

    def feed(self, text: str) -> list[list[str]]:
        """Read the next piece of the body; return the blocks it completes."""
        if len(self.body_start) < _BODY_SAMPLE_CHARS:
            self.body_start += text[:_BODY_SAMPLE_CHARS - len(self.body_start)]
        if self._after_cr and text.startswith("\n"):
            # That "\r\n" is complete now, even if nothing else is left of this piece.
            text = text[1:]
            self._after_cr = False
        if not text:
            return []
        self._after_cr = text.endswith("\r")
        if "\n" not in text and "\r" not in text:
            self._line.append(text)
            return []
        lines = self._LINE_BREAK.split("".join(self._line) + text)
        self._line = [lines.pop()]
        blocks: list[list[str]] = []
        for line in lines:
            if line:
                self._block.append(line)
            elif self._block:
                blocks.append(self._block)
                self._block = []
        return blocks

    def flush(self) -> list[str]:
        """Return the lines of the last block, which had no blank line after it."""
        line = "".join(self._line)
        self._line = []
        if line:
            self._block.append(line)
        block, self._block = self._block, []
        return block


def _parse_block(
    parser: ResponsesStreamParser, reader: _SSEBlockReader, lines: list[str]
) -> Optional[AssistantMessageChunk]:
    """Parse one SSE block; blocks after the closing event are ignored, even garbled ones."""
    if parser.finished:
        if any(line.strip() and not line.startswith(":") for line in lines):
            event_line = next((line for line in lines if line.startswith("event:")), "event: (none)")
            logger.debug("Ignored a Responses stream event after the closing event (%s).", event_line[:100])
        return None
    event = parse_sse_block(lines)
    if event is not None:
        reader.saw_event = True
    return parser.parse(event)


def _read_error(exc: httpx.HTTPError, partial: Optional[AssistantMessageChunk]) -> ResponsesStreamInterruptedError:
    """The broken-stream error for an error while the body was being read."""
    detail = str(exc).strip()
    described = f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__
    if isinstance(exc, httpx.DecodingError):
        return ResponsesStreamInterruptedError(
            f"Responses stream body could not be decoded before the response finished ({described}).",
            reason=ResponsesStreamInterruptedError.GARBLED_EVENT,
            partial=partial,
        )
    return ResponsesStreamInterruptedError(
        f"Responses stream connection was lost or timed out before the response finished ({described}).",
        reason=ResponsesStreamInterruptedError.CONNECTION_LOST,
        partial=partial,
    )


def _missing_closing_event_message(response: httpx.Response, reader: _SSEBlockReader) -> str:
    message = "Responses stream ended before its closing event (response.completed)."
    if reader.saw_event:
        return message
    # Nothing was read as an event: the reply is probably not an event stream (an error body,
    # a whole JSON reply, an HTML page), so show what it was.
    content_type = response.headers.get("content-type") or "none"
    body_start = " ".join(reader.body_start.split())
    return f"{message} No event was received (content type: {content_type}; body starts with: {body_start!r})."
