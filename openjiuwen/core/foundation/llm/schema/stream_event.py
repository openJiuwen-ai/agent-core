# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Typed stream updates for callers that ask: ``Model.stream(..., stream_events=True)``."""

from __future__ import annotations

from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict


class ModelStreamEventKind(str, Enum):
    """What a :class:`ModelStreamEvent` reports.

    A stream's updates come in this order: ``RESPONSE_STARTED``; for each output item,
    ``ITEM_STARTED``, its deltas and ``ITEM_DONE``; then one closing update:
    ``RESPONSE_DONE``, ``RESPONSE_FAILED`` or ``STREAM_INTERRUPTED``. Items written at the
    same time may interleave. ``PROVIDER_EVENT`` can come anywhere in between. A
    ``Model.stream`` timeout, or a reader that stops early, ends with no closing update.
    """

    RESPONSE_STARTED = "response_started"
    ITEM_STARTED = "item_started"
    REASONING_DELTA = "reasoning_delta"
    TEXT_DELTA = "text_delta"
    ARGUMENTS_DELTA = "arguments_delta"
    ITEM_DONE = "item_done"
    RESPONSE_DONE = "response_done"
    RESPONSE_FAILED = "response_failed"
    STREAM_INTERRUPTED = "stream_interrupted"
    PROVIDER_EVENT = "provider_event"


class ModelStreamEvent(BaseModel):
    """One typed update of a model stream.

    Updates ride on the stream's chunks (``AssistantMessageChunk.stream_events``). They
    come only from the OpenAI Responses API, and only to a caller that asks for them.
    A field a kind does not use is left at its default.

    - ``RESPONSE_STARTED``: ``response_id`` and ``model``, when the provider gave them.
    - ``ITEM_STARTED``, ``ITEM_DONE`` and the deltas describe one output item: its
      ``item_id``, ``item_type`` (``message``, ``reasoning``, ``function_call``, or a
      hosted-tool type such as ``web_search_call``) and ``output_index``. A function call
      also has ``call_id``, ``name`` and ``tool_call_index``, its position among the
      reply's tool calls (as ``ToolCall.index``) once known.
    - ``TEXT_DELTA``, ``REASONING_DELTA``, ``ARGUMENTS_DELTA``: ``delta`` is the same text
      the chunk adds to ``content``, ``reasoning_content`` or the call's ``arguments``, so
      joining the deltas gives what joining the chunks gives. Text, reasoning or arguments
      the provider sends only with the finished item still come as one delta, before
      ``ITEM_DONE``. A text delta has ``refusal=True`` when it is a refusal. A reasoning
      delta has ``part`` (``summary`` or ``text``) and, when streamed, ``part_index``; its
      text starts with a newline when a new part begins.
    - ``ITEM_DONE``: also ``status``, the item's status. Not the whole item: the reply's
      saved items hold it (``metadata["responses_items"]``).
    - ``RESPONSE_DONE``: ``response_id``, ``status`` (``completed`` or ``incomplete``) and,
      for an incomplete response, ``reason`` (for example ``max_output_tokens``).
    - ``RESPONSE_FAILED``: the provider reported a failed or cancelled response. ``status``
      is ``failed`` or ``cancelled``; ``reason`` is ``cancelled`` for a cancelled one (asking
      again would not help); ``message`` is the error's text; ``open_item_ids`` lists the
      items that started and never finished.
    - ``STREAM_INTERRUPTED``: the stream broke before its closing event. ``reason`` is
      ``connection_lost``, ``missing_closing_event`` or ``garbled_event`` (as
      ``ResponsesStreamInterruptedError.reason``); ``message`` and ``open_item_ids`` as above.
    - ``PROVIDER_EVENT``: an event the reader does not interpret (``response.metadata``,
      hosted-tool progress, annotations, any unknown type): ``event_type`` and ``data``,
      the event as received. ``data`` is a dict, so a provider event can't be hashed.

    The two failure updates come once the error is reported, just before the stream raises it.
    """

    model_config = ConfigDict(frozen=True)

    kind: ModelStreamEventKind
    response_id: Optional[str] = None
    model: Optional[str] = None
    item_id: Optional[str] = None
    item_type: Optional[str] = None
    output_index: Optional[int] = None
    call_id: Optional[str] = None
    name: Optional[str] = None
    tool_call_index: Optional[int] = None
    delta: str = ""
    refusal: bool = False
    part: Optional[str] = None
    part_index: Optional[int] = None
    status: Optional[str] = None
    reason: Optional[str] = None
    message: Optional[str] = None
    open_item_ids: tuple[str, ...] = ()
    event_type: Optional[str] = None
    data: Optional[dict[str, Any]] = None
