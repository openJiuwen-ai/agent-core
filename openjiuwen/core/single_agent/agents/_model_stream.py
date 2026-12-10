# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Frames ReActAgent's streaming path writes about the model stream itself.

- ``llm_stream_event``: one typed stream update (:class:`ModelStreamEvent`), only when
  ``ReActAgentConfig.stream_model_events`` is on.
- ``llm_stream_restart``: the answer shown so far is dropped because the model call is
  asked again. Written to every caller, whatever the options.
"""
from __future__ import annotations

from typing import Any, Optional

from openjiuwen.core.foundation.llm.schema.stream_event import ModelStreamEvent, ModelStreamEventKind
from openjiuwen.core.foundation.llm.utils.responses_utils import ResponsesStreamInterruptedError
from openjiuwen.core.session.stream import OutputSchema

LLM_STREAM_EVENT = "llm_stream_event"
LLM_STREAM_RESTART = "llm_stream_restart"
# Reasons of the closing update the agent writes when the provider gave none.
STREAM_STOPPED_REASON = "stream_stopped"
STREAM_TIMEOUT_REASON = "timeout"
MODEL_ERROR_REASON = "model_error"

# ctx.extra keys of the streaming path, and the reason a waiting steer stops an answer with.
RESTART_REASON_KEY = "_model_stream_restart_reason"
ATTEMPT_KEY = "_model_stream_attempt"
# How many steers the steering drain before a model call left waiting (a rail held them back).
STEERS_LEFT_KEY = "_model_stream_steers_left"
STOP_REASON_KEY = "_model_stream_stop_reason"
STEERING_STOP_REASON = "steering"

_CLOSING_KINDS = frozenset(
    {
        ModelStreamEventKind.RESPONSE_DONE,
        ModelStreamEventKind.RESPONSE_FAILED,
        ModelStreamEventKind.STREAM_INTERRUPTED,
    }
)
_STREAM_TIMEOUT_MARKER = "LLM stream timeout"
_MAX_MESSAGE_CHARS = 500


def carries_only_stream_events(chunk: Any) -> bool:
    """Whether a chunk holds typed updates and no model output (so it is not counted or timed)."""
    check = getattr(chunk, "carries_only_stream_events", None)
    return callable(check) and bool(check())


def stream_events_of(chunk: Any) -> tuple[ModelStreamEvent, ...]:
    """The typed updates a chunk carries (none unless a caller asked for them)."""
    events = getattr(chunk, "stream_events", None)
    return tuple(events) if events else ()


def stream_event_frame(event: ModelStreamEvent, index: int) -> OutputSchema:
    """An ``llm_stream_event`` frame: the update as JSON-safe fields, unset ones left out."""
    return OutputSchema(
        type=LLM_STREAM_EVENT,
        index=index,
        payload={"event": event.model_dump(mode="json", exclude_none=True), "result_type": "answer"},
    )


def stream_restart_frame(reason: str, retry: int) -> OutputSchema:
    """An ``llm_stream_restart`` frame: drop the answer shown so far, a new attempt follows."""
    return OutputSchema(
        type=LLM_STREAM_RESTART,
        index=0,
        payload={"reason": reason, "retry": retry, "result_type": "answer"},
    )


def stream_failure_reason(exc: BaseException) -> str:
    """Why a model stream failed, in the words of a stream update's ``reason``.

    A broken Responses stream gives its own reason (``connection_lost``,
    ``missing_closing_event``, ``garbled_event``); a ``Model.stream`` first-token or
    idle timeout gives ``timeout``; anything else ``model_error``.
    """
    seen: set[int] = set()
    current: Optional[BaseException] = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ResponsesStreamInterruptedError):
            return current.reason
        current = current.__cause__ or current.__context__
    if _STREAM_TIMEOUT_MARKER in str(exc):
        return STREAM_TIMEOUT_REASON
    return MODEL_ERROR_REASON


def short_message(text: str) -> str:
    """Keep an error text short enough for an update."""
    if len(text) <= _MAX_MESSAGE_CHARS:
        return text
    return f"{text[:_MAX_MESSAGE_CHARS - 3]}..."


class StreamUpdateTrail:
    """Follows one model call's updates: did they start, which items are open, were they closed."""

    def __init__(self) -> None:
        self.started = False
        self.closed = False
        self._open_item_ids: list[str] = []

    def note(self, event: ModelStreamEvent) -> None:
        """Record one update passed on to callers."""
        self.started = True
        if event.kind in _CLOSING_KINDS:
            self.closed = True
        elif event.kind is ModelStreamEventKind.ITEM_STARTED and event.item_id:
            self._open_item_ids.append(event.item_id)
        elif event.kind is ModelStreamEventKind.ITEM_DONE and event.item_id in self._open_item_ids:
            self._open_item_ids.remove(event.item_id)

    def closing_event(self, reason: str, message: str) -> Optional[ModelStreamEvent]:
        """A ``stream_interrupted`` update for updates that started and were never closed, else None."""
        if not self.started or self.closed:
            return None
        self.closed = True
        return ModelStreamEvent(
            kind=ModelStreamEventKind.STREAM_INTERRUPTED,
            reason=reason,
            message=short_message(message),
            open_item_ids=tuple(self._open_item_ids),
        )
